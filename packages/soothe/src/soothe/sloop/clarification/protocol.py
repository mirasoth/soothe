"""Protocol, request/answer dataclasses, and (de)serialization helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from soothe.sloop.clarification.origins import (
    CLARIFICATION_ORIGINS,
    ClarificationOrigin,
)

DeferKind = Literal[
    "explicit",
    "low_confidence",
    "structured_output_failed",
    "answer_was_question",
]


@dataclass(frozen=True)
class LoopStateView:
    """Read-only projection of loop state for clarification policies."""

    goal_id: str
    goal_description: str
    user_request: str
    iteration: int
    intent_classification: str | None
    plan_summary: str | None
    recent_step_outputs: tuple[str, ...]
    workspace_summary: str | None
    active_skills: tuple[str, ...]
    active_mcp_servers: tuple[str, ...]
    prior_clarifications: tuple[str, ...] = ()
    """Prior Q&A pairs from earlier clarifications in the same goal run.
    Format: `"Q: {question}\\nA: {answer} (source={source}, conf={confidence})"`.
    Empty tuple when no prior clarifications exist (first clarification in a goal).
    """
    tool_approval_allowlist: tuple[Mapping[str, Any], ...] = ()
    """Loop-scoped `{"tool", "signature"}` records from prior human approvals.
    Populated by the live view builder from graph state; not serialized into
    `pending_clarification` (it is separate persisted graph state)."""


@dataclass(frozen=True)
class ClarificationRequest:
    """A structured clarification question bundle emitted by a loop station."""

    questions: tuple
    """Structured (dict) or plain-string questions. Structured dicts carry
    question/header/options; plain strings are used by HITL origins and the
    degraded fallback."""
    origin_node: ClarificationOrigin
    origin_interrupt_id: str
    loop_state: LoopStateView
    metadata: Mapping[str, Any] = field(default_factory=dict)
    """Origin-specific payload. For `tool_approval`:
    `{"action_requests": [...]}` so the approval pipeline can inspect tool
    names and args directly. Empty for other origins."""
    resume_turn: bool = False
    """True on a clarification-resume replay: the question's card already
    exists, so the policy must not re-announce it (formerly read through
    `metadata["resume_turn"]` at three sites)."""


@dataclass(frozen=True)
class ClarificationAnswer:
    """Resolved answers to a ClarificationRequest with provenance."""

    answers: tuple[str, ...]
    source: Literal["human", "veritas", "fallback", "static", "retry"]
    """Answer provenance.

    `human` (relay) and `veritas` (LLM) are the only values produced today.
    `retry` is the autopilot honest-sentinel answer (not a real answer —
    the directive-history filters classify it structurally). `static`
    (rule/allow-deny decisions) and `fallback` are retained purely
    for deserialization compatibility: deterministic verdicts moved
    into the inline gates, but persisted answers from earlier runs still
    carry these values and must keep loading.
    """
    confidence: float | None = None
    defer: bool = False
    audit: Mapping[str, Any] = field(default_factory=dict)


class ClarificationDeferredError(Exception):
    """Raised by a policy when no answer is available.

    `await_clarification` translates this into `awaiting_clarification`
    goal status and terminates the loop until the question is answered
    out-of-band (e.g. by `soothe goal answer ...`).

    The constructor attaches a `kind: DeferKind` so operators can distinguish
    legitimate "I don't know" defers from forced ones (e.g. the LLM produced
    malformed structured output). The kind is propagated into the
    `LOOP_CLARIFICATION_DEFERRED` event payload.
    """

    def __init__(
        self,
        reason: str,
        request: ClarificationRequest,
        *,
        kind: DeferKind = "explicit",
    ) -> None:
        """Store reason, request, and defer kind for relay propagation."""
        super().__init__(reason)
        self.reason = reason
        self.request = request
        self.kind: DeferKind = kind


class ClarificationPolicy(Protocol):
    """Resolve a :class:`ClarificationRequest` into a :class:`ClarificationAnswer`.

    Implementations: :class:`InteractiveClarificationPolicy` (TUI relay) and
    :class:`AutoClarificationPolicy` (`veritas` subagent).
    """

    async def answer(self, request: ClarificationRequest) -> ClarificationAnswer:
        """Resolve a clarification request into an answer."""
        ...


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _view_to_state(view: LoopStateView) -> dict[str, Any]:
    return {
        "goal_id": view.goal_id,
        "goal_description": view.goal_description,
        "user_request": view.user_request,
        "iteration": view.iteration,
        "intent_classification": view.intent_classification,
        "plan_summary": view.plan_summary,
        "recent_step_outputs": list(view.recent_step_outputs),
        "workspace_summary": view.workspace_summary,
        "active_skills": list(view.active_skills),
        "active_mcp_servers": list(view.active_mcp_servers),
        "prior_clarifications": list(view.prior_clarifications),
    }


def _view_from_state(d: Mapping[str, Any] | Any) -> LoopStateView:
    if not isinstance(d, Mapping):
        d = {}
    return LoopStateView(
        goal_id=str(d.get("goal_id", "")),
        goal_description=str(d.get("goal_description", "")),
        user_request=str(d.get("user_request", "")),
        iteration=_safe_int(d.get("iteration", 0)),
        intent_classification=d.get("intent_classification"),
        plan_summary=d.get("plan_summary"),
        recent_step_outputs=tuple(d.get("recent_step_outputs", []) or []),
        workspace_summary=d.get("workspace_summary"),
        active_skills=tuple(d.get("active_skills", []) or []),
        active_mcp_servers=tuple(d.get("active_mcp_servers", []) or []),
        prior_clarifications=tuple(d.get("prior_clarifications", []) or []),
    )


def request_to_state(req: ClarificationRequest) -> dict[str, Any]:
    """Serialize a request for LangGraph channel storage (JSON-safe)."""
    return {
        "questions": list(req.questions),
        "origin_node": req.origin_node,
        "origin_interrupt_id": req.origin_interrupt_id,
        "loop_state": _view_to_state(req.loop_state),
        "metadata": dict(req.metadata) if req.metadata else {},
        "resume_turn": bool(req.resume_turn),
    }


def request_from_state(d: Mapping[str, Any]) -> ClarificationRequest:
    """Inverse of :func:`request_to_state`."""
    origin = d.get("origin_node")
    if origin not in CLARIFICATION_ORIGINS:
        msg = f"invalid origin_node: {origin!r}"
        raise ValueError(msg)
    raw_questions = d.get("questions", []) or []
    if isinstance(raw_questions, str):
        questions = (raw_questions.strip(),) if raw_questions.strip() else ()
    elif isinstance(raw_questions, (list, tuple)):
        # Preserve structured dicts (RFC-622 §9c); flatten only plain strings.
        questions = tuple(
            q if isinstance(q, dict) else str(q).strip()
            for q in raw_questions
            if (q.get("question", "").strip() if isinstance(q, dict) else str(q).strip())
        )
    else:
        questions = ()
    if not questions:
        msg = "clarification request requires at least one non-empty question"
        raise ValueError(msg)
    return ClarificationRequest(
        questions=questions,
        origin_node=origin,  # type: ignore[arg-type]
        origin_interrupt_id=str(d.get("origin_interrupt_id", "")),
        loop_state=_view_from_state(d.get("loop_state", {})),
        metadata=dict(d.get("metadata", {}) or {}),
        # Legacy checkpoints carry the flag inside metadata only.
        resume_turn=bool(d.get("resume_turn", False))
        or bool((d.get("metadata", {}) or {}).get("resume_turn")),
    )


def answer_to_state(ans: ClarificationAnswer) -> dict[str, Any]:
    """Serialize an answer for LangGraph channel storage (JSON-safe)."""
    return {
        "answers": list(ans.answers),
        "source": ans.source,
        "confidence": ans.confidence,
        "defer": ans.defer,
        "audit": dict(ans.audit),
    }


def answer_from_state(d: Mapping[str, Any]) -> ClarificationAnswer:
    """Inverse of :func:`answer_to_state`."""
    source = d.get("source")
    if source not in ("human", "veritas", "fallback", "static", "retry"):
        msg = f"invalid source: {source!r}"
        raise ValueError(msg)
    return ClarificationAnswer(
        answers=tuple(d.get("answers", []) or []),
        source=source,
        confidence=d.get("confidence"),
        defer=bool(d.get("defer", False)),
        audit=dict(d.get("audit", {}) or {}),
    )


def decode_resume_answers(payload: Any) -> list[str] | None:
    """Decode a resume payload into its answer list, or `None`.

    Single owner of the answer-carrier shape (`str`, `dict` with an
    `answers` / `answer` key, or a bare `list`) — the interactive policy and
    the inline ask_user gate previously hand-rolled this parse with drifting
    edge behavior (missing-key dict, whitespace). Answers are always
    stripped; `None` means the payload carries no answers.
    """
    if payload is None:
        return None
    if isinstance(payload, str):
        raw: list[Any] = [payload]
    elif isinstance(payload, dict):
        val = payload.get("answers", payload.get("answer"))
        if val is None:
            return None
        if isinstance(val, str):
            raw = [val]
        elif isinstance(val, list):
            raw = val
        else:
            return None
    elif isinstance(payload, list):
        raw = payload
    else:
        return None
    return [str(a).strip() for a in raw]


def merge_answer_audit(answer: ClarificationAnswer, **extra: Any) -> ClarificationAnswer:
    """Return a copy of `answer` with `extra` setdefault'ed into its audit."""
    audit = dict(answer.audit or {})
    for key, value in extra.items():
        audit.setdefault(key, value)
    return ClarificationAnswer(
        answers=answer.answers,
        source=answer.source,
        confidence=answer.confidence,
        defer=answer.defer,
        audit=audit,
    )
