"""Interactive (TUI relay) clarification policy."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from langgraph.types import interrupt

from soothe.events.catalog import CLARIFICATION_REQUESTED
from soothe.sloop.clarification.gate_kinds import (
    METADATA_AUTO_ANSWER,
    MODE_MANUAL,
    VeritasProposal,
    requested_payload_with_proposal,
)
from soothe.sloop.clarification.interrupt_kinds import INTERRUPT_TYPE_CLARIFICATION
from soothe.sloop.clarification.origins import (
    ORIGIN_PLAN_MODE_REVIEW,
    ORIGIN_TOOL_APPROVAL,
)
from soothe.sloop.clarification.protocol import (
    ClarificationAnswer,
    ClarificationDeferredError,
    ClarificationRequest,
    decode_resume_answers,
    merge_answer_audit,
)

EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]

logger = logging.getLogger(__name__)


class InteractiveClarificationPolicy:
    """Relay clarifications to a human via the TUI with a durable pause.

    Tool-approval requests arrive from `AutoModeMiddleware` with
    the escalated safety `rule_id` in `request.metadata["escalated_rule_id"]`
    (deterministic verdicts never reach the station). The rule id is stamped
    onto the human answer's audit so `node_execute` records a rule-level
    allowlist override.
    """

    def __init__(
        self,
        emit: EmitFn | None = None,
    ) -> None:
        """Wire the emit callback."""
        self._emit = emit
        self._escalated_rule_id: str | None = None

    def bind_emit(self, emit: EmitFn) -> None:
        """Attach the runtime emit callback."""
        self._emit = emit

    async def answer(self, request: ClarificationRequest) -> ClarificationAnswer:
        """Pause for a human answer.  `await_clarification` already emitted."""
        self._escalated_rule_id = self._metadata_rule_id(request)
        answer = await self._answer(request, announce=False)
        return self._merge_escalated_rule_id(answer)

    async def answer_as_manual_fallback(
        self,
        request: ClarificationRequest,
        *,
        announce: bool = True,
        auto_answer: tuple[str, ...] | None = None,
        auto_confidence: float | None = None,
        confirm_timeout_s: float = 0.0,
        auto_rationale: str | None = None,
    ) -> ClarificationAnswer:
        """Re-announce as a human-visible gate then pause (auto→manual upgrade).

        The TUI only mounts the interactive card for `manual` and
        `auto_confirm` emits; resume replays pass `announce=False` since the
        card already exists. With `auto_answer` the pause is a confirm window
        over a veritas proposal: the surface preselects the
        proposal and may apply it when the window expires.
        """
        self._escalated_rule_id = self._metadata_rule_id(request)
        # The duck-typed boundary keeps its kwargs (the auto policy and the
        # confirm-window tests call it); internally everything below this
        # point carries one proposal object.
        proposal = (
            VeritasProposal(
                answers=auto_answer,
                confidence=auto_confidence,
                rationale=auto_rationale,
                confirm_timeout_s=confirm_timeout_s,
            )
            if auto_answer is not None
            else None
        )
        answer = await self._answer(request, announce=announce, proposal=proposal)
        return self._merge_escalated_rule_id(answer)

    @staticmethod
    def _metadata_rule_id(request: ClarificationRequest) -> str | None:
        """Safety rule id attached by the middleware gate, if any."""
        raw = request.metadata.get("escalated_rule_id") if request.metadata else None
        return str(raw) if raw else None

    def _merge_escalated_rule_id(self, answer: ClarificationAnswer) -> ClarificationAnswer:
        """Stamp the escalated safety rule_id onto a human answer's audit."""
        rule_id = self._escalated_rule_id
        self._escalated_rule_id = None
        if not rule_id:
            return answer
        return merge_answer_audit(answer, escalated_rule_id=rule_id)

    async def _answer(
        self,
        request: ClarificationRequest,
        *,
        announce: bool,
        proposal: VeritasProposal | None = None,
    ) -> ClarificationAnswer:
        proposing = proposal is not None and proposal.has_confirm_window
        if announce and self._emit is not None:
            payload: dict[str, Any] = {
                "questions": list(request.questions),
                "origin_node": request.origin_node,
                "mode": MODE_MANUAL,
                "step_id": str((request.metadata or {}).get("step_id") or ""),
            }
            if proposing:
                assert proposal is not None  # narrowed by `proposing`
                # Single construction of the proposal keys (station parity
                # through `requested_payload_with_proposal`).
                requested_payload_with_proposal(payload, proposal)
            await self._emit(CLARIFICATION_REQUESTED, payload)

        interrupt_payload: dict[str, Any] = {
            "type": INTERRUPT_TYPE_CLARIFICATION,
            "interrupt_id": request.origin_interrupt_id,
            "questions": list(request.questions),
        }
        if proposing:
            assert proposal is not None  # narrowed by `proposing`
            interrupt_payload[METADATA_AUTO_ANSWER] = list(proposal.answers)
        payload = interrupt(interrupt_payload)

        answers = self._extract_answers(
            payload, expected=len(request.questions), origin=request.origin_node
        )
        if answers is None:
            raise ClarificationDeferredError(
                "operator dismissed clarification (no answer)",
                request,
                kind="explicit",
            )

        return self._answer_with_provenance(
            tuple(answers),
            proposal=proposal.answers if proposing else None,
            confidence=proposal.confidence if proposal is not None else None,
            rationale=proposal.rationale if proposal is not None else None,
        )

    @staticmethod
    def _answer_with_provenance(
        answers: tuple[str, ...],
        *,
        proposal: tuple[str, ...] | None,
        confidence: float | None,
        rationale: str | None = None,
    ) -> ClarificationAnswer:
        """Attribute a resumed answer to veritas or the human.

        A resume that returns the proposal verbatim is the veritas answer
        (applied by the confirm window or explicitly confirmed); anything
        else is a human answer that overrode the proposal.
        """
        if proposal is None:
            return ClarificationAnswer(answers=answers, source="human")
        # Action-selector origins pad a trailing empty comment slot on
        # resume; compare the substantive answers only.
        if tuple(a for a in answers if a) == tuple(a for a in proposal if a):
            audit: dict[str, Any] = {"auto_answer_confirmed": True}
            if rationale:
                audit["rationale"] = rationale
            return ClarificationAnswer(
                answers=answers,
                source="veritas",
                confidence=confidence,
                audit=audit,
            )
        return ClarificationAnswer(
            answers=answers,
            source="human",
            audit={"overrode_auto_answer": True, "auto_answer": list(proposal)},
        )

    # RFC-634 removed the station-side static pre-filter (the
    # `AutoModeMiddleware` gate resolves deterministic verdicts inline), so
    # every request reaching this policy needs its own human pause.

    @staticmethod
    def _extract_answers(
        payload: Any, *, expected: int, origin: str | None = None
    ) -> list[str] | None:
        stripped = InteractiveClarificationPolicy._normalize_payload(payload)
        if stripped is None:
            return None

        # Action-selector origins (plan-mode review, tool approval) send
        # [action, optional-comment]; only the action field (index 0) is
        # required — the trailing comment is legitimately blank (approve) or
        # carries edit/refine args. Treat a non-empty action as answered and
        # pad / truncate to the expected length instead of dismissing the
        # whole answer (the TUI always submits both slots).
        if (
            origin in (ORIGIN_PLAN_MODE_REVIEW, ORIGIN_TOOL_APPROVAL)
            and expected in (1, 2)
            and stripped
            and stripped[0]
        ):
            # Preserve the comment (index 1) even when expected=1 — the host
            # decoder (parse_plan_review_answers / answer_to_decision) reads
            # it from answer.answers[1].
            if len(stripped) == 1:
                stripped.append("")
            # Don't truncate — return both [action, comment].
            return stripped

        # Multi-tool approval gates (expected > 2): one decision slot per
        # pending tool call. A trailing comment (Edit/Refine prose) appended
        # by the TUI must not dismiss the whole answer — drop the extras;
        # per-slot decisions are what the host decoder consumes.
        if (
            origin == ORIGIN_TOOL_APPROVAL
            and expected > 2
            and stripped
            and stripped[0]
            and len(stripped) > expected
        ):
            stripped = stripped[:expected]

        if any(not a for a in stripped):
            return None

        if len(stripped) == expected:
            return stripped
        if len(stripped) == 1 and expected > 1:
            # broadcast single answer when caller didn't split per-question
            return stripped * expected
        return None

    @staticmethod
    def _normalize_payload(payload: Any) -> list[str] | None:
        """Extract a raw answer list from an interrupt payload, or `None`.

        Single owner: `protocol.decode_resume_answers` (the inline gate's
        distribution path parses the same shape through it).
        """
        return decode_resume_answers(payload)


__all__ = ["EmitFn", "InteractiveClarificationPolicy"]
