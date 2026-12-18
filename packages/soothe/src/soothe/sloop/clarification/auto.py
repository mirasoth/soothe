"""Auto-mode clarification policy backed by the veritas subagent."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from soothe.sloop.clarification.directive_history import VERITAS_RETRY_SENTINEL
from soothe.sloop.clarification.gate_kinds import (
    VeritasProposal,
    auto_answer_from_metadata,
    classify_gate,
    classify_veritas_result,
    tool_approval_proposal_labels,
    veritas_answers,
)
from soothe.sloop.clarification.origins import ORIGIN_TOOL_APPROVAL
from soothe.sloop.clarification.protocol import (
    ClarificationAnswer,
    ClarificationDeferredError,
    ClarificationPolicy,
    ClarificationRequest,
    DeferKind,
)
from soothe.subagents.veritas.schemas import VeritasAnswerSchema

logger = logging.getLogger(__name__)

VeritasAnswerFn = Callable[[ClarificationRequest], Awaitable[VeritasAnswerSchema]]

DEFAULT_MIN_CONFIDENCE = 0.65
DEFAULT_CONFIRM_TIMEOUT_S = 10.0

# DeferKind → reason_template.
_REASON_TEMPLATES: dict[DeferKind, str] = {
    "structured_output_failed": "veritas structured output failed: {rationale}",
    "low_confidence": "veritas low confidence ({conf:.2f} < {min:.2f})",
    "explicit": "veritas explicit defer (confidence={conf:.2f})",
    "answer_was_question": "veritas answer was a question",
}

# Sentinel answer for autopilot retry — tells the LLM to try a different
# action (IG-797: honest sentinel — declares itself NOT an answer). Single
# source in directive_history; the prior-answer filters recognize it there.
_RETRY_SENTINEL = VERITAS_RETRY_SENTINEL


class AutoClarificationPolicy:
    """Delegate clarifications to veritas; fall back on any failure.

    Routing is `gate_kinds.classify_gate` — the same classifier
    the ask_user middleware and both `clarification_requested` emitters use:

    - `human` (plan_mode_review, rail_pause, coverage_gate; tool_approval
      without a human): straight to the human relay, veritas is never
      consulted. TUI: relay. Autopilot: synthetic retry answer or hard defer.
    - `auto_confirm` (a human is attached; execute, tool_approval): veritas
      answers; a confident answer is *proposed* to the human through the
      interactive park with a confirm window (`auto_confirm_timeout_s`).
    - `auto` (no human): the veritas answer applies immediately.

    A tool approval is never granted by veritas alone: without a human it is a
    `human` gate, and with the confirm window disabled it parks as a plain
    human gate instead of applying the proposal.
    """

    def __init__(
        self,
        veritas_answer: VeritasAnswerFn,
        *,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        interactive_fallback: ClarificationPolicy | None = None,
        degrade_to_manual_on_failure: bool = True,
        autopilot_retry_on_fail: bool = True,
        confirm_timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S,
    ) -> None:
        """Wire veritas and the fallback policy."""
        self._veritas_answer = veritas_answer
        self._min_confidence = min_confidence
        self._interactive_fallback = interactive_fallback
        self._degrade_to_manual_on_failure = degrade_to_manual_on_failure
        self._autopilot_retry_on_fail = autopilot_retry_on_fail
        self._confirm_timeout_s = confirm_timeout_s

    @property
    def min_confidence(self) -> float:
        """Minimum veritas confidence threshold for auto-answering."""
        return self._min_confidence

    @property
    def confirm_timeout_s(self) -> float:
        """Seconds a proposed veritas answer waits for the human (0 = none)."""
        return self._confirm_timeout_s

    @property
    def degrade_to_manual_on_failure(self) -> bool:
        """Whether to fall back to interactive policy on veritas failure."""
        return self._degrade_to_manual_on_failure

    @property
    def autopilot_retry_on_fail(self) -> bool:
        """Whether to emit a synthetic retry answer when veritas fails."""
        return self._autopilot_retry_on_fail

    @property
    def interactive_fallback(self) -> ClarificationPolicy | None:
        """Interactive policy used when auto-answering is unavailable."""
        return self._interactive_fallback

    @property
    def human_attached(self) -> bool:
        """Single owner of "a human relay is attached" inside this policy.

        Every internal branch previously re-spelled
        `self._interactive_fallback is not None` (six copies); the gate
        classifier consumes the same fact through `human_attached_to`.
        """
        return self._interactive_fallback is not None

    async def answer(self, request: ClarificationRequest) -> ClarificationAnswer:
        """Resolve a clarification request via relay, veritas, or fallback."""
        # --- structural human gates: veritas routes straight to the relay ---
        if self._gate_for(request) == "human":
            return await self._answer_human_relay(request)

        proposal = auto_answer_from_metadata(request.metadata)

        # --- resume replay: the human answer is already in flight ---
        # The park happened because veritas deferred this exact request (or
        # proposed an answer nobody confirmed yet); re-running the LLM on the
        # resume turn would answer the same question again (a wasted ~50s
        # round trip) before degrading to the relay that consumes the
        # recorded human answer anyway.
        if (request.resume_turn or request.metadata.get("resume_turn")) and self.human_attached:
            logger.info(
                "[clarification] resume replay (origin=%s); consuming human answer "
                "(skipping veritas)",
                request.origin_node,
            )
            return await self._delegate_to_fallback(request, announce=False, proposal=proposal)

        # --- veritas LLM auto-answer (execute, …) ---
        return await self._answer_veritas(request)

    def _gate_for(self, request: ClarificationRequest) -> str:
        """Gate kind for `request` under this policy's human attachment."""
        return classify_gate(request.origin_node, human_attached=self.human_attached)

    async def _answer_human_relay(self, request: ClarificationRequest) -> ClarificationAnswer:
        """Structural human-gate origins skip veritas entirely.

        Review/pause semantics (`plan_mode_review`, `rail_pause`), the eval's
        direction-choice gate (`coverage_gate`) and a tool approval nobody
        can confirm require a human by definition; they route straight to the
        interactive relay. `await_clarification` already emitted with
        `mode=manual`, so we call `answer()` directly (no re-announce).
        """
        if self.human_attached:
            logger.info(
                "[clarification] origin=%s is a human gate; routing to relay (skipping veritas)",
                request.origin_node,
            )
            return await self._interactive_fallback.answer(request)
        # No human — try autopilot retry, else hard defer.
        if self._autopilot_retry_on_fail:
            return self._build_retry_answer(request)
        raise ClarificationDeferredError(
            f"origin {request.origin_node} requires manual confirmation",
            request,
            kind="explicit",
        )

    async def _answer_veritas(self, request: ClarificationRequest) -> ClarificationAnswer:
        """Veritas LLM auto-answer with confidence-based fallback.

        Requests carrying the `gate_deferred` marker already ran
        veritas inline (`AskUserGateMiddleware`) — skip the LLM call and
        route straight through the fallback ladder (human when attached,
        autopilot retry, hard defer). The marker may carry the confident
        answer as a proposal for the human to confirm.

        On any veritas failure (DeferKind is not None):
        - TUI: route to the interactive relay when
          `degrade_to_manual_on_failure` is True.
        - Autopilot: return a synthetic retry answer when
          `autopilot_retry_on_fail` is True, prompting the LLM to try a
          different action.
        - Otherwise: hard defer.

        On a confident answer with a human attached, the answer is proposed
        through the interactive park (confirm window) unless the window is
        disabled; without a human it applies immediately.
        """
        if request.metadata.get("gate_deferred"):
            return await self._answer_gate_deferred(request)

        result = await self._veritas_answer(request)
        kind = self._classify(result)

        if kind is not None:
            reason = self._reason_for(kind, result)
            # Path 1: TUI — degrade to manual on any failure.
            if self._degrade_to_manual_on_failure and self.human_attached:
                if kind == "structured_output_failed":
                    logger.warning(
                        "[veritas] structured output failed; falling back to interactive relay"
                    )
                else:
                    logger.info(
                        "[veritas] %s; degrading to interactive relay",
                        kind,
                    )
                return await self._delegate_to_fallback(request)

            # Path 2: Autopilot — synthetic retry so the LLM tries again.
            if self._autopilot_retry_on_fail and self._interactive_fallback is None:
                logger.info(
                    "[veritas] %s; autopilot retry (letting LLM try a different action)",
                    kind,
                )
                return self._build_retry_answer(request)

            # Path 3: hard defer.
            raise ClarificationDeferredError(reason, request, kind=kind)

        answers = veritas_answers(result)
        if answers is None:
            # Empty answers — same fallback logic as above.
            reason = "veritas returned empty answer(s)"
            if self._degrade_to_manual_on_failure and self.human_attached:
                logger.info("[veritas] empty answers; degrading to interactive relay")
                return await self._delegate_to_fallback(request)
            if self._autopilot_retry_on_fail and self._interactive_fallback is None:
                logger.info("[veritas] empty answers; autopilot retry")
                return self._build_retry_answer(request)
            raise ClarificationDeferredError(reason, request, kind="explicit")

        if request.origin_node == ORIGIN_TOOL_APPROVAL:
            answers = tool_approval_proposal_labels(request.questions, answers)
            if answers is None:
                # Unrecognized or unlabelled approval tokens: never let a
                # malformed proposal fail safe to a silent reject.
                logger.info(
                    "[veritas] tool_approval answer is not a decision label; degrading to human"
                )
                return await self._delegate_to_fallback(request)
            if self.human_attached and self._confirm_timeout_s <= 0:
                # An approval is only granted by a confirmation.
                return await self._delegate_to_fallback(request)

        if self.human_attached and self._confirm_timeout_s > 0:
            logger.info(
                "[veritas] confidence=%.2f; proposing answer to the human (confirm window %.0fs)",
                result.confidence,
                self._confirm_timeout_s,
            )
            return await self._delegate_to_fallback(
                request,
                proposal=VeritasProposal(
                    answers=answers,
                    confidence=result.confidence,
                    rationale=result.rationale,
                ),
            )

        return ClarificationAnswer(
            answers=answers,
            source="veritas",
            confidence=result.confidence,
            defer=False,
            audit={"rationale": result.rationale},
        )

    async def _answer_gate_deferred(self, request: ClarificationRequest) -> ClarificationAnswer:
        """Route a gate-deferred question through the fallback ladder.

        `AskUserGateMiddleware` already ran veritas inline. Either veritas
        deferred (genuine "I don't know") or it answered confidently and the
        answer rides on the metadata as a proposal for the human to confirm
        proposal. The station goes straight to the human relay when one
        is attached, applies a proposal when nobody can confirm it, returns
        the autopilot retry sentinel when enabled, or hard-defers (parks).

        Resume replays pass ``announce=False`` so the already-mounted TUI
        card is not re-announced (the human answer is consumed in flight).
        """
        kind = str(request.metadata.get("gate_deferred_kind") or "explicit")
        if kind not in _REASON_TEMPLATES:
            # Legacy checkpoints wrote a gate-mode token here; only defer kinds
            # belong in the deferred-event taxonomy (out-of-taxonomy values
            # previously flowed onto the wire as `defer_kind`).
            kind = "explicit"
        proposal = auto_answer_from_metadata(request.metadata)
        if self.human_attached:
            announce = not (request.resume_turn or request.metadata.get("resume_turn"))
            if announce:
                logger.info(
                    "[clarification] ask_user gate %s (kind=%s); routing to human",
                    "confident — proposing veritas answer" if proposal else "deferred",
                    kind,
                )
            else:
                logger.info(
                    "[clarification] ask_user gate deferred (kind=%s); resume replay (no re-announce)",
                    kind,
                )
            full_proposal = (
                VeritasProposal(
                    answers=proposal.answers,
                    confidence=proposal.confidence,
                    rationale=(
                        str(request.metadata.get("auto_rationale"))
                        if request.metadata.get("auto_rationale")
                        else None
                    ),
                    confirm_timeout_s=self._confirm_timeout_s,
                )
                if proposal is not None
                else None
            )
            return await self._delegate_to_fallback(
                request,
                announce=announce,
                proposal=full_proposal,
            )
        if proposal is not None:
            # Nobody can confirm the proposal: the veritas answer stands.
            logger.info(
                "[clarification] ask_user gate confident (kind=%s); applying veritas answer", kind
            )
            return ClarificationAnswer(
                answers=proposal.answers,
                source="veritas",
                confidence=proposal.confidence,
                audit={"rationale": request.metadata.get("auto_rationale")},
            )
        if self._autopilot_retry_on_fail:
            logger.info("[clarification] ask_user gate deferred (kind=%s); autopilot retry", kind)
            return self._build_retry_answer(request)
        raise ClarificationDeferredError(
            f"ask_user gate deferred (kind={kind})",
            request,
            kind=kind,  # type: ignore[arg-type]
        )

    def _build_retry_answer(self, request: ClarificationRequest) -> ClarificationAnswer:
        """Build a synthetic retry answer for autopilot mode.

        The sentinel `"(retry)"` is fed back to the CoreAgent as the tool
        result for the ask_user / tool_approval interrupt, prompting the LLM
        to try a different action instead of parking the goal.
        """
        n_questions = len(request.questions) or 1
        return ClarificationAnswer(
            answers=tuple([_RETRY_SENTINEL] * n_questions),
            source="retry",
            confidence=0.0,
            audit={"reason": "veritas failed; autopilot retry"},
        )

    async def _delegate_to_fallback(
        self,
        request: ClarificationRequest,
        *,
        announce: bool = True,
        proposal: VeritasProposal | None = None,
    ) -> ClarificationAnswer:
        """Route to the interactive relay with auto→manual re-announce.

        Prefers `answer_as_manual_fallback` (human-visible emit) over bare
        `answer()`. `announce=False` for resume replays, where the card
        already exists. A `proposal` turns the pause into a confirm window
        over the veritas answer; it is only passed when present so fallbacks
        with the two-argument signature keep working.
        """
        fallback = self._interactive_fallback
        upgrade = getattr(fallback, "answer_as_manual_fallback", None)
        if callable(upgrade):
            if proposal is None:
                return await upgrade(request, announce=announce)
            return await upgrade(
                request,
                announce=announce,
                auto_answer=proposal.answers,
                auto_confidence=proposal.confidence,
                confirm_timeout_s=proposal.confirm_timeout_s or self._confirm_timeout_s,
                auto_rationale=proposal.rationale,
            )
        return await fallback.answer(request)

    def _classify(self, result: VeritasAnswerSchema) -> DeferKind | None:
        """Resolve a veritas result to a :data:`DeferKind`, or `None` to accept."""
        return classify_veritas_result(result, min_confidence=self._min_confidence)

    def _reason_for(self, kind: DeferKind, result: VeritasAnswerSchema) -> str:
        """Build the defer reason message for the given kind."""
        template = _REASON_TEMPLATES.get(kind, "veritas deferred")
        return template.format(
            rationale=result.rationale,
            conf=result.confidence,
            min=self._min_confidence,
        )


__all__ = ["AutoClarificationPolicy", "VeritasAnswerFn"]
