"""Inline veritas fast path for `ask_user` tool calls.

`AskUserGateMiddleware` runs veritas in ``aafter_model`` and, when no human
is attached (or the step runs in bypass mode), answers confident questions
with a synthetic `ToolMessage` (zero interrupts). With a human attached a
confident answer is *proposed*: it rides on the ``gate_deferred`` interrupt
as ``auto_answer`` so the station parks on the interactive relay and the
human can confirm or override it. Defer / failure outcomes are
re-emitted as a ``gate_deferred`` interrupt too, so the station skips its
own veritas call; without an attached human they hard-defer (goal parks in
awaiting_clarification) unless the operator opted into
`autopilot_retry_on_fail`.

Channel closure invariants: every ask_user question ends in
exactly one of — a veritas answer, a human answer, an explicit unanswered
sentinel, or a park. Malformed ask_user args are stripped with an
instructive error in ALL modes (their native interrupt is uncapturable
and would terminate the step stream). In bypass mode the gate activates
regardless of clarification mode: veritas still answers confident
questions, and defers render an honest bypass sentinel (never a fake
answer). Non-answer outcomes emit `CLARIFICATION_UNANSWERED`.
"""

from __future__ import annotations

import logging
from typing import Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import interrupt

from soothe.events.catalog import CLARIFICATION_AUTO_ANSWERED, CLARIFICATION_UNANSWERED
from soothe.sloop.clarification.auto import DEFAULT_MIN_CONFIDENCE
from soothe.sloop.clarification.directive_history import (
    BYPASS_SENTINEL,
    VERITAS_NO_ANSWER_SENTINEL,
    VERITAS_RETRY_SENTINEL,
)
from soothe.sloop.clarification.gate_kinds import (
    METADATA_AUTO_ANSWER,
    METADATA_AUTO_CONFIDENCE,
    MODE_AUTO_CONFIRM,
    AskUserResumeMarker,
    VeritasProposal,
    classify_gate,
    classify_veritas_result,
    veritas_answers,
)
from soothe.sloop.clarification.interrupt_kinds import INTERRUPT_TYPE_ASK_USER
from soothe.sloop.clarification.origins import ORIGIN_EXECUTE
from soothe.sloop.clarification.protocol import (
    ClarificationRequest,
    LoopStateView,
    decode_resume_answers,
)
from soothe.sloop.middleware.auto_mode_context import AutoModeContext
from soothe.sloop.middleware.observability import stream_observability_event
from soothe.sloop.utils.config_keys import (
    SOOTHE_ASK_USER_RESUME_KEY,
    SOOTHE_VERITAS_LOOP_ID_KEY,
    SOOTHE_VERITAS_LOOP_VIEW_KEY,
    read_veritas_loop_view,
)
from soothe.subagents.veritas.schemas import VeritasAnswerSchema
from soothe.utils.text import truncate_text

logger = logging.getLogger(__name__)

_ASK_USER_TOOL = "ask_user"
GATE_KIND_AUTO_CONFIRM = MODE_AUTO_CONFIRM

# Configurable key the executor writes the per-step LoopStateView under.
_LOOP_VIEW_KEY = SOOTHE_VERITAS_LOOP_VIEW_KEY
_LOOP_ID_KEY = SOOTHE_VERITAS_LOOP_ID_KEY

# Honest sentinels — they declare themselves NOT answers, so the agent never
# mistakes them for one (IG-797 closure invariant). Single source in
# directive_history; the prior-answer filters recognize the same constants.
_BYPASS_SENTINEL = BYPASS_SENTINEL
_RETRY_SENTINEL = VERITAS_RETRY_SENTINEL
_NO_ANSWER_SENTINEL = VERITAS_NO_ANSWER_SENTINEL


class _GateOutcome:
    """One ask_user call's gate outcome.

    `state` is the single classification; the boolean dimensions consumers
    read (confident / failed / inline_retry / malformed / needs_confirm) are
    derived properties, so no consumer replays the flag-priority table the
    four constructor booleans previously required. `kind` is companion data:
    the defer kind on DEFERRED states, the failure detail on FAILED states.
    """

    CONFIDENT = "confident"
    """Veritas answered above bar — resolves inline without a human."""
    DEFERRED = "deferred"
    """Parks on the human (gate interrupt); `kind` carries the defer kind."""
    FAILED = "failed"
    """Veritas call failed; `kind` carries the failure detail."""
    INLINE_RETRY = "inline_retry"
    """Honest retry sentinel rendered inline — never reaches the interrupt."""
    MALFORMED = "malformed"
    """Uncapturable ask_user args — must never reach the real tool."""
    PASSTHROUGH = "passthrough"
    """No gate leg ran (resume replay / non-auto mode)."""
    # IG-816: a confident answer with a human attached rides on the
    # deferred interrupt as a proposal instead of applying inline.
    PROPOSAL = "proposal"
    """Confident answer rides on the deferred interrupt for human confirm."""

    __slots__ = ("questions", "result", "kind", "state")

    def __init__(
        self,
        state: str,
        questions: list[dict[str, Any]] | None = None,
        result: VeritasAnswerSchema | None = None,
        kind: str | None = None,
    ) -> None:
        self.state = state
        self.questions = questions or []
        self.result = result
        self.kind = kind

    @property
    def confident(self) -> bool:
        """True when the outcome resolves inline without a human."""
        return self.state == self.CONFIDENT and self.result is not None

    @property
    def failed(self) -> bool:
        return self.state in (self.FAILED, self.INLINE_RETRY)

    @property
    def inline_retry(self) -> bool:
        return self.state == self.INLINE_RETRY

    @property
    def malformed(self) -> bool:
        return self.state == self.MALFORMED

    # IG-816: veritas answered confidently and a human is attached —
    # the answer rides on the deferred interrupt as a proposal instead of
    # being applied inline.
    @property
    def needs_confirm(self) -> bool:
        return self.state == self.PROPOSAL


class AskUserGateMiddleware(AgentMiddleware):
    """Inline veritas fast path for `ask_user` calls. See module docstring."""

    def __init__(
        self,
        veritas_answer: Any,
        *,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        default_clarification_mode: str = "auto",
        autopilot_retry_on_fail: bool = True,
    ) -> None:
        """Wire the veritas callable and gate posture.

        Args:
            veritas_answer: Async callable taking a `ClarificationRequest`
                and returning a `VeritasAnswerSchema` (the subagent's
                `answer`, model-bound at build time).
            min_confidence: Confidence threshold (mirrors the station policy).
            default_clarification_mode: Fallback when the per-run mode is
                absent from `configurable`.
            autopilot_retry_on_fail: Render the honest retry sentinel inline
                when no human is attached and veritas fails/defers (explicit
                operator opt-in — default is park: the interrupt hard-defers
                and the goal waits for a human).
        """
        super().__init__()
        self._veritas_answer = veritas_answer
        self._min_confidence = min_confidence
        self._default_mode = default_clarification_mode
        self._autopilot_retry_on_fail = autopilot_retry_on_fail

    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Answer confident ask_user calls inline; defer the rest."""
        try:
            messages = state["messages"] if state is not None else None
        except (KeyError, TypeError):
            return None
        if not messages:
            return None
        last_ai_msg = next((msg for msg in reversed(messages) if isinstance(msg, AIMessage)), None)
        if not last_ai_msg or not last_ai_msg.tool_calls:
            return None

        gated = [
            (idx, tc)
            for idx, tc in enumerate(last_ai_msg.tool_calls)
            if tc.get("name") == _ASK_USER_TOOL
        ]
        if not gated:
            return None

        ctx = AutoModeContext.from_runtime(runtime, default_mode=self._default_mode)
        view = self._loop_view(ctx)
        if view is None:
            return None
        resume_marker = self._resume_marker(ctx)
        if resume_marker is not None:
            logger.info(
                "[ask_user_gate] clarification resume replay; skipping veritas "
                "(human answer queued as the interrupt resume value)"
            )
        # Veritas leg activates in auto mode, or in bypass mode (defers
        # render the honest bypass sentinel). The validation leg below runs
        # in EVERY mode: malformed ask_user args must never reach the real
        # tool — its interrupt is uncapturable and terminates the step
        # stream.
        veritas_leg = ctx.bypass or ctx.clarification_mode == "auto"

        outcomes: list[tuple[int, Any, _GateOutcome]] = []
        for idx, tc in gated:
            questions = self._extract_questions(tc)
            if not questions:
                outcomes.append((idx, tc, _GateOutcome(_GateOutcome.MALFORMED)))
                continue
            if resume_marker is not None:
                outcomes.append((idx, tc, _GateOutcome(_GateOutcome.PASSTHROUGH, questions)))
            elif veritas_leg:
                outcomes.append((idx, tc, await self._evaluate(tc, questions, ctx, view)))
            else:
                # Non-auto mode: a valid ask_user passes through to the
                # native human interrupt (manual relay / plan review).
                outcomes.append((idx, tc, _GateOutcome(_GateOutcome.PASSTHROUGH)))

        # Confident outcomes resolve inline; inline-retry outcomes never reach
        # the interrupt. Remaining deferred outcomes bundle into one gate
        # interrupt — unless bypass mode routes them to the retry sentinel.
        deferred = [
            (idx, tc, o)
            for idx, tc, o in outcomes
            if not o.confident and not o.inline_retry and o.questions
        ]
        answers_by_idx: dict[int, str] = {}
        if deferred and not ctx.bypass:
            payload: dict[str, Any] = {
                "type": INTERRUPT_TYPE_ASK_USER,
                "questions": [q for _, _, o in deferred for q in o.questions],
                "gate_deferred": True,
            }
            proposal = _bundle_proposal(deferred)
            if proposal is not None:
                # Every deferred call is a confident answer awaiting the
                # human's confirmation: the station proposes the whole set.
                # `gate_proposed` marks the proposal; `gate_deferred_kind`
                # carries only a defer kind (a gate-mode token here previously
                # leaked into the deferred-event taxonomy downstream).
                payload["gate_proposed"] = True
                payload["gate_deferred_kind"] = "explicit"
                payload[METADATA_AUTO_ANSWER] = list(proposal.answers)
                payload[METADATA_AUTO_CONFIDENCE] = proposal.confidence
                payload["auto_rationale"] = proposal.rationale
            else:
                payload["gate_deferred_kind"] = next(
                    (o.kind for _, _, o in deferred if o.kind), "explicit"
                )
            resumed = interrupt(payload)
            self._distribute_answers(deferred, resumed, answers_by_idx)

        revised: list[Any] = []
        artificial: list[ToolMessage] = []
        changed = False
        outcome_by_idx = {idx: (tc, o) for idx, tc, o in outcomes}
        for idx, tc in enumerate(last_ai_msg.tool_calls):
            entry = outcome_by_idx.get(idx)
            if entry is None:
                revised.append(tc)
                continue
            _, outcome = entry

            def synthetic(content: str, *, status: str | None = None, _tc: Any = tc) -> ToolMessage:
                """One shape for a gate-synthesized ask_user tool message."""
                kwargs: dict[str, Any] = {
                    "content": content,
                    "name": _ASK_USER_TOOL,
                    "tool_call_id": _tc["id"],
                }
                if status is not None:
                    kwargs["status"] = status
                return ToolMessage(**kwargs)

            if outcome.malformed:
                artificial.append(
                    synthetic(
                        "ask_user was called with malformed or empty "
                        "questions; the call was not executed. Re-emit "
                        "the tool call with at least one valid question.",
                        status="error",
                    )
                )
                self._notify_unanswered(outcome, "malformed", ctx)
                changed = True
                continue
            if outcome.confident:
                content = self._render_answers(outcome.questions, list(outcome.result.answers))
                artificial.append(synthetic(content))
                self._notify_answered(outcome)
                changed = True
                continue
            if outcome.inline_retry:
                # B-a: bypass renders the honest bypass sentinel; the
                # autopilot opt-in retry renders the deferred sentinel.
                # Neither pretends to be an answer.
                sentinel = _BYPASS_SENTINEL if ctx.bypass else _RETRY_SENTINEL
                content = self._render_answers(
                    outcome.questions, [sentinel] * len(outcome.questions)
                )
                artificial.append(synthetic(content))
                self._notify_unanswered(outcome, "bypass" if ctx.bypass else "autopilot_retry", ctx)
                changed = True
                continue
            if idx in answers_by_idx:
                artificial.append(synthetic(answers_by_idx[idx]))
                changed = True
                continue
            # Interrupted but no answer slice — treat as dismissal.
            if outcome.questions:
                artificial.append(
                    synthetic("Clarification dismissed without an answer. Decide how to proceed.")
                )
                self._notify_unanswered(outcome, "dismissed", ctx)
                changed = True
                continue
            revised.append(tc)

        if not changed and not artificial:
            return None
        last_ai_msg.tool_calls = revised
        return {"messages": [last_ai_msg, *artificial]}

    async def _evaluate(
        self,
        tool_call: Any,
        questions: list[dict[str, Any]],
        ctx: AutoModeContext,
        view: LoopStateView,
    ) -> _GateOutcome:
        """Run veritas inline for one ask_user call (questions pre-parsed)."""
        request = ClarificationRequest(
            questions=tuple(questions),
            origin_node=ORIGIN_EXECUTE,
            origin_interrupt_id=f"gate:{tool_call.get('id') or 'ask_user'}",
            loop_state=view,
        )
        try:
            result = await self._veritas_answer(
                request,
                thread_id=str(ctx.configurable.get("thread_id") or "") or None,
                loop_id=str(ctx.configurable.get(_LOOP_ID_KEY) or "") or None,
            )
        except Exception:
            logger.warning(
                "[ask_user_gate] veritas call failed; falling back to station path",
                exc_info=True,
            )
            # Bypass or autopilot opt-in: honest inline sentinel; else
            # interrupt so the outcome parks for the human. Single owner of
            # the eligibility conjunction (the defer path below reads the same
            # predicate — a one-site change would desynchronize the two).
            if self._inline_retry_eligible(ctx):
                return _GateOutcome(
                    _GateOutcome.INLINE_RETRY, questions, None, "structured_output_failed"
                )
            return _GateOutcome(_GateOutcome.FAILED, questions, None, "structured_output_failed")

        kind = classify_veritas_result(result, min_confidence=self._min_confidence)
        if kind is None:
            if veritas_answers(result) is None:
                return _GateOutcome(_GateOutcome.DEFERRED, questions, None, "explicit")
            # Bypass mode never parks on the human: the gate is `auto` there.
            gate = classify_gate(
                request.origin_node, human_attached=ctx.human_attached and not ctx.bypass
            )
            if gate == "auto_confirm":
                return _GateOutcome(_GateOutcome.PROPOSAL, questions, result)
            return _GateOutcome(_GateOutcome.CONFIDENT, questions, result)

        # Defer / failure: bypass or autopilot opt-in renders the honest
        # inline sentinel; anything else defers (park-capable) for the human.
        if self._inline_retry_eligible(ctx):
            return _GateOutcome(_GateOutcome.INLINE_RETRY, questions, None, kind)
        return _GateOutcome(_GateOutcome.DEFERRED, questions, None, kind)

    @staticmethod
    def _extract_questions(tool_call: Any) -> list[dict[str, Any]] | None:
        """Parse the ask_user tool call's questions via the tool's coercion."""
        from soothe.coreagent.tools.ask_user import _AskUserArgs

        args = tool_call.get("args") or {}
        if not isinstance(args, dict):
            return None
        try:
            parsed = _AskUserArgs.model_validate(dict(args))
        except Exception:
            logger.warning("[ask_user_gate] unparseable ask_user args; passing through")
            return None
        return [q.model_dump() for q in parsed.questions]

    @staticmethod
    def _render_answers(questions: list[dict[str, Any]], answers: list[str]) -> str:
        """Render the synthetic ToolMessage exactly like the tool does."""
        from soothe.coreagent.tools.ask_user import _format_answers

        return _format_answers(questions, {"answers": answers})

    @staticmethod
    def _loop_view(ctx: AutoModeContext) -> LoopStateView | None:
        """Read the per-step LoopStateView from configurable (shared reader)."""
        return read_veritas_loop_view(ctx.configurable)

    def _inline_retry_eligible(self, ctx: AutoModeContext) -> bool:
        """Single owner of the bypass / autopilot-retry eligibility conjunction.

        The failure path and the defer path read the same decision; spelling
        it twice let the two outcomes drift apart on a one-site edit.
        """
        return ctx.bypass or (not ctx.human_attached and self._autopilot_retry_on_fail)

    @staticmethod
    def _resume_marker(ctx: AutoModeContext) -> AskUserResumeMarker | None:
        """Consume the armed clarification-resume marker once, if present.

        The marker is one-shot on read: `aafter_model` runs again for every
        `ask_user` in the step, so an armed marker must never answer a later,
        genuinely new question. Disarming here (rather than only after the
        deferred interrupt) closes that window even when the replayed stream
        resolves inline or takes a non-interrupt path.
        """
        marker = ctx.configurable.get(SOOTHE_ASK_USER_RESUME_KEY)
        if isinstance(marker, AskUserResumeMarker) and marker.armed:
            marker.armed = False
            return marker
        return None

    def _distribute_answers(
        self,
        deferred: list[tuple[int, Any, _GateOutcome]],
        resumed: Any,
        answers_by_idx: dict[int, str],
    ) -> None:
        """Map the resume payload's answers back onto the deferred calls.

        Decoding goes through `protocol.decode_resume_answers` — the same
        single owner the interactive policy uses (a missing-key dict and an
        empty/absent payload are both "no answers"; the answers are stripped).
        """
        flat = decode_resume_answers(resumed) or []
        if not flat:
            return
        pos = 0
        for idx, _, outcome in deferred:
            n = len(outcome.questions)
            if not n:
                continue
            # Broadcast a single answer across all questions (station parity).
            if len(flat) == 1:
                slice_ = flat * n
            else:
                slice_ = flat[pos : pos + n]
                # Missing slots render an explicit no-answer marker — never
                # a fabricated duplicate of the last answer (IG-797).
                while len(slice_) < n:
                    slice_.append(_NO_ANSWER_SENTINEL)
            pos += n
            answers_by_idx[idx] = self._render_answers(outcome.questions, slice_)

    def _notify_answered(self, outcome: _GateOutcome) -> None:
        """Log and stream-emit an inline answer for history accounting."""
        preview = truncate_text(
            " | ".join(q.get("question", "") for q in outcome.questions),
            limit=160,
        )
        logger.info(
            "[ask_user_gate] answered inline (%d question(s), confidence=%.2f): %s",
            len(outcome.questions),
            outcome.result.confidence,
            preview,
        )
        stream_observability_event(
            {
                "type": CLARIFICATION_AUTO_ANSWERED,
                "questions": outcome.questions,
                "answers": list(outcome.result.answers),
                "confidence": outcome.result.confidence,
                "source": "veritas",
            }
        )

    def _notify_unanswered(self, outcome: _GateOutcome, kind: str, ctx: AutoModeContext) -> None:
        """Log and stream-emit a non-answer termination for observability."""
        preview = truncate_text(
            " | ".join(q.get("question", "") for q in outcome.questions),
            limit=160,
        )
        logger.info(
            "[ask_user_gate] ask_user terminated without an answer (kind=%s, "
            "mode=%s, bypass=%s): %s",
            kind,
            ctx.clarification_mode,
            ctx.bypass,
            preview,
        )
        stream_observability_event(
            {
                "type": CLARIFICATION_UNANSWERED,
                "kind": kind,
                "mode": ctx.clarification_mode,
                "bypass": ctx.bypass,
                "questions": outcome.questions,
            }
        )


def _bundle_proposal(
    deferred: list[tuple[int, Any, _GateOutcome]],
) -> tuple[tuple[str, ...], float, str] | None:
    """Veritas proposal for a deferred bundle, or `None` for a human gate.

    A bundle is proposable only when every deferred call is a confident
    answer awaiting confirmation; one genuine defer makes the whole bundle a
    human decision. Confidence is the minimum across the calls.
    """
    answers: list[str] = []
    confidence: float | None = None
    rationales: list[str] = []
    for _, _, outcome in deferred:
        if not outcome.needs_confirm or outcome.result is None:
            return None
        answers.extend(str(a).strip() for a in outcome.result.answers)
        value = float(outcome.result.confidence)
        confidence = value if confidence is None else min(confidence, value)
        rationales.append(str(outcome.result.rationale or ""))
    return VeritasProposal(
        answers=tuple(answers),
        confidence=float(confidence or 0.0),
        rationale=" | ".join(r for r in rationales if r),
    )


__all__ = ["AskUserGateMiddleware"]
