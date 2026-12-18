"""Recognize structured clarifications emitted by CoreAgent / deepagents."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from soothe.sloop.clarification.approval_options import decision_options
from soothe.sloop.clarification.gate_kinds import (
    METADATA_AUTO_ANSWER,
    METADATA_AUTO_CONFIDENCE,
)
from soothe.sloop.clarification.interrupt_kinds import (
    INTERRUPT_TYPE_ASK_USER,
    InterruptKind,
    classify_interrupt_payload,
)
from soothe.sloop.clarification.origins import ORIGIN_TOOL_APPROVAL
from soothe.sloop.clarification.protocol import (
    ClarificationOrigin,
    ClarificationRequest,
    LoopStateView,
)
from soothe.utils.text import truncate_text

# Tool-call arg keys whose values are most informative for surfacing an
# approval prompt (path, command). Ordered by priority.
_INFORMATIVE_ARG_KEYS: tuple[str, ...] = (
    "file_path",
    "path",
    "directory",
    "command",
    "pattern",
    "target_path",
    "url",
)


class ClarificationDetector:
    """Detect structured clarifications from a LangGraph stream."""

    def from_interrupt(
        self,
        value: Any,
        *,
        interrupt_id: str,
        origin_node: ClarificationOrigin,
        loop_state: LoopStateView,
    ) -> ClarificationRequest | None:
        """Return a request if `value` is a structured `ask_user` interrupt."""
        if not isinstance(value, Mapping):
            return None
        if value.get("type") != INTERRUPT_TYPE_ASK_USER:
            return None
        questions = self._extract_questions(value)
        if not questions:
            return None
        metadata: dict[str, Any] = {}
        # RFC-635: the AskUserGate already ran veritas inline and deferred —
        # the station policy skips its own veritas call (no double LLM).
        if value.get("gate_deferred"):
            metadata["gate_deferred"] = True
            if value.get("gate_proposed"):
                metadata["gate_proposed"] = True
            raw_kind = value.get("gate_deferred_kind")
            if isinstance(raw_kind, str) and raw_kind.strip():
                metadata["gate_deferred_kind"] = raw_kind
            # IG-816: a confident answer awaiting the human's confirmation
            # rides on the interrupt; persist it on the request so it survives
            # the relay checkpoint into the resume turn.
            raw_proposal = value.get(METADATA_AUTO_ANSWER)
            if isinstance(raw_proposal, list) and raw_proposal:
                metadata[METADATA_AUTO_ANSWER] = [str(a) for a in raw_proposal]
                raw_confidence = value.get(METADATA_AUTO_CONFIDENCE)
                if isinstance(raw_confidence, (int, float)) and not isinstance(
                    raw_confidence, bool
                ):
                    metadata[METADATA_AUTO_CONFIDENCE] = float(raw_confidence)
                raw_rationale = value.get("auto_rationale")
                if isinstance(raw_rationale, str) and raw_rationale.strip():
                    metadata["auto_rationale"] = raw_rationale
        return ClarificationRequest(
            questions=questions,
            origin_node=origin_node,
            origin_interrupt_id=interrupt_id,
            loop_state=loop_state,
            metadata=metadata,
        )

    def from_tool_approval_interrupt(
        self,
        value: Any,
        *,
        interrupt_id: str,
        loop_state: LoopStateView,
    ) -> ClarificationRequest | None:
        """Return a request if `value` is a deepagents `action_requests` interrupt.

        Builds an approval question per pending tool call so the TUI can render
        an Approve / Reject prompt. The origin is always `tool_approval`
        and the request resumes at `EXECUTE` (the step that issued the call).
        """
        if not isinstance(value, Mapping):
            return None
        action_requests = value.get("action_requests")
        if not isinstance(action_requests, list) or not action_requests:
            return None
        questions = tuple(
            q
            for q in (
                self._format_action_request(ar) for ar in action_requests if isinstance(ar, Mapping)
            )
            if q
        )
        if not questions:
            return None
        metadata: dict[str, Any] = {"action_requests": list(action_requests)}
        # RFC-634: the AutoModeMiddleware gate stamps the escalated safety
        # rule id so the human's approval records a rule-level allowlist
        # override in node_execute.
        escalated_rule_id = value.get("escalated_rule_id")
        if isinstance(escalated_rule_id, str) and escalated_rule_id.strip():
            metadata["escalated_rule_id"] = escalated_rule_id
        return ClarificationRequest(
            questions=questions,
            origin_node=ORIGIN_TOOL_APPROVAL,
            origin_interrupt_id=interrupt_id,
            loop_state=loop_state,
            metadata=metadata,
        )

    def detect(
        self,
        value: Any,
        *,
        interrupt_id: str,
        loop_state: LoopStateView,
        origin_node: ClarificationOrigin = "execute",
    ) -> ClarificationRequest | None:
        """Route an interrupt payload to the right request constructor.

        Single entry point replacing the per-shape `from_*` branching in the
        executor. Selection is by `classify_interrupt_payload`:

        - `TOOL_APPROVAL` → tool-approval (origin forced to
          `ORIGIN_TOOL_APPROVAL`).
        - `ASK_USER` → execute-origin question (origin from caller).
        - anything else → `None` (not a structured clarification).

        `from_interrupt` / `from_tool_approval_interrupt` remain as public
        delegating constructors; this method just picks between them.
        """
        kind = classify_interrupt_payload(value)
        if kind is InterruptKind.TOOL_APPROVAL:
            return self.from_tool_approval_interrupt(
                value,
                interrupt_id=interrupt_id,
                loop_state=loop_state,
            )
        if kind is InterruptKind.ASK_USER:
            return self.from_interrupt(
                value,
                interrupt_id=interrupt_id,
                origin_node=origin_node,
                loop_state=loop_state,
            )
        return None

    @staticmethod
    def _extract_questions(value: Mapping[str, Any]) -> tuple:
        """Extract questions from an ask_user interrupt payload.

        Preserves structured dicts (QuestionSpec with question,
        header, options) when the payload carries them; falls back to
        plain strings for in-flight interrupts.
        """
        raw = value.get("questions")
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            cleaned: list[str | dict] = []
            for q in raw:
                if isinstance(q, dict):
                    # Structured: preserve if title is non-empty.
                    title = str(q.get("question", "") or "").strip()
                    if title:
                        cleaned.append(q)
                elif str(q).strip():
                    cleaned.append(str(q).strip())
            if cleaned:
                return tuple(cleaned)
        single = value.get("question")
        if isinstance(single, str) and single.strip():
            return (single.strip(),)
        return ()

    # Maximum length of the informative arg value in the approval prompt.
    _MAX_ARG_PREVIEW = 120

    @staticmethod
    def _format_action_request(ar: Mapping[str, Any]) -> dict | None:
        """Render one pending tool call as a structured approval QuestionSpec."""
        name = str(ar.get("name") or "").strip()
        if not name:
            return None
        args = ar.get("args")
        detail = ""
        if isinstance(args, Mapping):
            for key in _INFORMATIVE_ARG_KEYS:
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    val_str = truncate_text(
                        val.strip(),
                        limit=ClarificationDetector._MAX_ARG_PREVIEW,
                        marker="…",
                        strip=False,
                    )
                    detail = f" ({key}={val_str})"
                    break
            if not detail and args:
                first_val = next(iter(args.values()), None)
                if isinstance(first_val, str) and first_val.strip():
                    detail = f" ({truncate_text(first_val.strip(), limit=ClarificationDetector._MAX_ARG_PREVIEW, marker='…', strip=False)})"
        title = f"Approve {name}{detail}?"
        return {
            # Space-saving: the question stays short — the card header right
            # above already carries the tool name and argument preview.
            "question": "Approve this action?",
            "header": title,
            # IG-797: shared decision vocabulary — every human-decision
            # surface renders the same options, "Approve & remember" included
            # when the action has a generalizable grant.
            "options": decision_options(name, args if isinstance(args, Mapping) else {}),
        }
