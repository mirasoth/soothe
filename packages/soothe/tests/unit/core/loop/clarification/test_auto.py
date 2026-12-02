"""Unit tests for AutoClarificationPolicy."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from soothe.sloop.clarification.auto import AutoClarificationPolicy
from soothe.sloop.clarification.origins import (
    ORIGIN_COVERAGE_GATE,
    ORIGIN_EXECUTE,
    ORIGIN_PLAN_MODE_REVIEW,
    ORIGIN_RAIL_PAUSE,
    ORIGIN_TOOL_APPROVAL,
)
from soothe.sloop.clarification.protocol import (
    ClarificationAnswer,
    ClarificationDeferredError,
    ClarificationRequest,
    LoopStateView,
)
from soothe.subagents.veritas.schemas import VeritasAnswerSchema


def _request(*, origin_node: str = ORIGIN_EXECUTE) -> ClarificationRequest:
    return ClarificationRequest(
        questions=("What aspect to refine?",),
        origin_node=origin_node,  # type: ignore[arg-type]
        origin_interrupt_id="i1",
        loop_state=LoopStateView(
            goal_id="g",
            goal_description="",
            user_request="",
            iteration=0,
            intent_classification=None,
            plan_summary=None,
            recent_step_outputs=(),
            workspace_summary=None,
            active_skills=(),
            active_mcp_servers=(),
        ),
    )


_APPROVAL_META: dict[str, Any] = {
    "action_requests": [{"name": "run_command", "args": {"command": "pytest -xvs"}}]
}


def _tool_approval_request(command: str) -> ClarificationRequest:
    return ClarificationRequest(
        questions=("Approve run_command?",),
        origin_node=ORIGIN_TOOL_APPROVAL,  # type: ignore[arg-type]
        origin_interrupt_id="iTA",
        loop_state=LoopStateView(
            goal_id="g",
            goal_description="",
            user_request="",
            iteration=0,
            intent_classification=None,
            plan_summary=None,
            recent_step_outputs=(),
            workspace_summary=None,
            active_skills=(),
            active_mcp_servers=(),
        ),
        metadata=_APPROVAL_META,
    )


def _veritas_returning(schema: VeritasAnswerSchema):
    async def _fn(_req: ClarificationRequest) -> VeritasAnswerSchema:
        return schema

    return _fn


class _RecordingFallback:
    """Stand-in ClarificationPolicy that records invocations."""

    def __init__(self, answer: ClarificationAnswer) -> None:
        self._answer = answer
        self.calls: list[ClarificationRequest] = []

    async def answer(self, request: ClarificationRequest) -> ClarificationAnswer:
        self.calls.append(request)
        return self._answer


class _AnnounceFallback:
    """Fallback that tracks answer vs answer_as_manual_fallback calls."""

    def __init__(self, answer: ClarificationAnswer | None = None) -> None:
        self._answer = answer or ClarificationAnswer(
            answers=("operator says X",), source="human", confidence=None
        )
        self.answer_calls = 0
        self.upgrade_calls = 0
        self.upgrade_announces: list[bool] = []
        self.upgrade_kwargs: list[dict[str, Any]] = []

    async def answer(self, request: ClarificationRequest) -> ClarificationAnswer:
        self.answer_calls += 1
        return self._answer

    async def answer_as_manual_fallback(
        self, request: ClarificationRequest, *, announce: bool = True, **kwargs: Any
    ) -> ClarificationAnswer:
        self.upgrade_calls += 1
        self.upgrade_announces.append(announce)
        self.upgrade_kwargs.append(kwargs)
        auto = kwargs.get("auto_answer")
        if auto is not None:
            return ClarificationAnswer(answers=tuple(auto), source="veritas")
        return self._answer


# ---- success path (unchanged) ----


@pytest.mark.asyncio
async def test_high_confidence_returns_answer() -> None:
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(
                answers=["auth flows"],
                confidence=0.9,
                defer=False,
                rationale="user said refine auth",
            )
        )
    )
    ans = await policy.answer(_request())
    assert ans.source == "veritas"
    assert ans.answers == ("auth flows",)
    assert ans.confidence == pytest.approx(0.9)
    assert ans.audit == {"rationale": "user said refine auth"}


# ---- TUI: all veritas failures degrade to manual (IG-768) ----


@pytest.mark.asyncio
async def test_structured_output_failed_delegates_to_fallback() -> None:
    fallback_answer = ClarificationAnswer(
        answers=("operator says auth",), source="human", confidence=None
    )
    fallback = _RecordingFallback(fallback_answer)
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(
                answers=[],
                confidence=0.0,
                defer=True,
                rationale="structured_output_failed: provider error",
            )
        ),
        interactive_fallback=fallback,
    )
    request = _request()
    ans = await policy.answer(request)
    assert ans is fallback_answer
    assert fallback.calls == [request]


@pytest.mark.asyncio
async def test_structured_output_failed_uses_manual_fallback_announce() -> None:
    """Interactive fallback must use answer_as_manual_fallback (auto→manual)."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(
                answers=[],
                confidence=0.0,
                defer=True,
                rationale="structured_output_failed: provider error",
            )
        ),
        interactive_fallback=fallback,  # type: ignore[arg-type]
    )
    ans = await policy.answer(_request())
    assert ans is fallback._answer  # noqa: SLF001
    assert fallback.upgrade_calls == 1
    assert fallback.answer_calls == 0


@pytest.mark.asyncio
async def test_low_confidence_degrades_to_fallback_when_enabled() -> None:
    """With degrade_to_manual_on_failure=True, low-confidence routes to interactive fallback."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["guess"], confidence=0.2, defer=False)),
        interactive_fallback=fallback,  # type: ignore[arg-type]
    )
    ans = await policy.answer(_request())
    assert ans is fallback._answer  # noqa: SLF001
    assert fallback.upgrade_calls == 1
    assert fallback.answer_calls == 0


@pytest.mark.asyncio
async def test_explicit_defer_degrades_to_fallback_when_enabled() -> None:
    """Explicit defer now also degrades to manual when a fallback is wired."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(
                answers=[], confidence=0.0, defer=True, rationale="real uncertainty"
            )
        ),
        interactive_fallback=fallback,  # type: ignore[arg-type]
    )
    ans = await policy.answer(_request())
    assert ans is fallback._answer  # noqa: SLF001
    assert fallback.upgrade_calls == 1
    assert fallback.answer_calls == 0


@pytest.mark.asyncio
async def test_answer_was_question_degrades_to_fallback_when_enabled() -> None:
    """answer_was_question now also degrades to manual when a fallback is wired."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(
                answers=[],
                confidence=0.0,
                defer=True,
                rationale="answer_was_question",
            )
        ),
        interactive_fallback=fallback,  # type: ignore[arg-type]
    )
    ans = await policy.answer(_request())
    assert ans is fallback._answer  # noqa: SLF001
    assert fallback.upgrade_calls == 1
    assert fallback.answer_calls == 0


@pytest.mark.asyncio
async def test_empty_answers_degrades_to_fallback_when_enabled() -> None:
    """Empty veritas answers also degrade to manual when a fallback is wired."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(answers=["  "], confidence=0.95, defer=False, rationale="blank")
        ),
        interactive_fallback=fallback,  # type: ignore[arg-type]
    )
    ans = await policy.answer(_request())
    assert ans is fallback._answer  # noqa: SLF001
    assert fallback.upgrade_calls == 1
    assert fallback.answer_calls == 0


# ---- TUI: opt-out of degrade (hard defer on non-structured failures) ----


@pytest.mark.asyncio
async def test_low_confidence_hard_defers_when_degrade_disabled() -> None:
    """With degrade_to_manual_on_failure=False, low-confidence hard-defers."""
    fallback_answer = ClarificationAnswer(answers=("x",), source="human", confidence=None)
    fallback = _RecordingFallback(fallback_answer)
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["guess"], confidence=0.2, defer=False)),
        interactive_fallback=fallback,
        degrade_to_manual_on_failure=False,
    )
    with pytest.raises(ClarificationDeferredError) as exc_info:
        await policy.answer(_request())
    assert exc_info.value.kind == "low_confidence"
    assert fallback.calls == []


@pytest.mark.asyncio
async def test_explicit_defer_hard_defers_when_degrade_disabled() -> None:
    """With degrade_to_manual_on_failure=False, explicit defer hard-defers."""
    fallback_answer = ClarificationAnswer(answers=("x",), source="human", confidence=None)
    fallback = _RecordingFallback(fallback_answer)
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(
                answers=[], confidence=0.0, defer=True, rationale="real uncertainty"
            )
        ),
        interactive_fallback=fallback,
        degrade_to_manual_on_failure=False,
    )
    with pytest.raises(ClarificationDeferredError) as exc_info:
        await policy.answer(_request())
    assert exc_info.value.kind == "explicit"
    assert fallback.calls == []


# ---- autopilot: veritas failure → retry (IG-768) ----


@pytest.mark.asyncio
async def test_autopilot_retry_on_low_confidence() -> None:
    """Headless (no fallback): low confidence returns a retry answer."""
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["guess"], confidence=0.2, defer=False)),
        # No interactive_fallback — simulates autopilot.
    )
    ans = await policy.answer(_request())
    assert ans.source == "retry"
    assert ans.answers[0].startswith("(no answer available")
    assert ans.confidence == 0.0
    assert ans.audit["reason"] == "veritas failed; autopilot retry"


@pytest.mark.asyncio
async def test_autopilot_retry_on_explicit_defer() -> None:
    """Headless: explicit defer returns a retry answer."""
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(
                answers=[], confidence=0.0, defer=True, rationale="real uncertainty"
            )
        ),
    )
    ans = await policy.answer(_request())
    assert ans.source == "retry"
    assert ans.answers[0].startswith("(no answer available")


@pytest.mark.asyncio
async def test_autopilot_retry_on_structured_output_failed() -> None:
    """Headless: structured output failure returns a retry answer."""
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(
                answers=[],
                confidence=0.0,
                defer=True,
                rationale="structured_output_failed: validation error",
            )
        ),
    )
    ans = await policy.answer(_request())
    assert ans.source == "retry"
    assert ans.answers[0].startswith("(no answer available")


@pytest.mark.asyncio
async def test_autopilot_retry_on_answer_was_question() -> None:
    """Headless: answer_was_question returns a retry answer."""
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(
                answers=[],
                confidence=0.0,
                defer=True,
                rationale="answer_was_question",
            )
        ),
    )
    ans = await policy.answer(_request())
    assert ans.source == "retry"
    assert ans.answers[0].startswith("(no answer available")


@pytest.mark.asyncio
async def test_autopilot_retry_on_empty_answers() -> None:
    """Headless: empty veritas answers return a retry answer."""
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(answers=["  "], confidence=0.95, defer=False, rationale="blank")
        ),
    )
    ans = await policy.answer(_request())
    assert ans.source == "retry"
    assert ans.answers[0].startswith("(no answer available")


@pytest.mark.asyncio
async def test_autopilot_retry_multi_question() -> None:
    """Retry answer has one sentinel per question."""
    request = ClarificationRequest(
        questions=("Q1?", "Q2?"),
        origin_node=ORIGIN_EXECUTE,
        origin_interrupt_id="i1",
        loop_state=LoopStateView(
            goal_id="g",
            goal_description="",
            user_request="",
            iteration=0,
            intent_classification=None,
            plan_summary=None,
            recent_step_outputs=(),
            workspace_summary=None,
            active_skills=(),
            active_mcp_servers=(),
        ),
    )
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["guess"], confidence=0.1, defer=False)),
    )
    ans = await policy.answer(request)
    assert ans.source == "retry"
    assert len(ans.answers) == 2
    assert all(a.startswith("(no answer available") for a in ans.answers)


# ---- autopilot: opt-out of retry (legacy hard defer) ----


@pytest.mark.asyncio
async def test_autopilot_hard_defer_when_retry_disabled() -> None:
    """With autopilot_retry_on_fail=False, veritas failures hard-defer (legacy)."""
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["guess"], confidence=0.2, defer=False)),
        autopilot_retry_on_fail=False,
    )
    with pytest.raises(ClarificationDeferredError) as exc_info:
        await policy.answer(_request())
    assert exc_info.value.kind == "low_confidence"


# ---- TUI + autopilot precedence ----


@pytest.mark.asyncio
async def test_tui_fallback_takes_precedence_over_autopilot_retry() -> None:
    """When both fallback and retry are available, TUI fallback wins."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["guess"], confidence=0.2, defer=False)),
        interactive_fallback=fallback,  # type: ignore[arg-type]
        autopilot_retry_on_fail=True,
    )
    ans = await policy.answer(_request())
    assert fallback.upgrade_calls == 1
    assert ans.source == "human"


# ---- properties ----


def test_degrade_to_manual_on_failure_property() -> None:
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["x"], confidence=0.9, defer=False)),
    )
    assert policy.degrade_to_manual_on_failure is True

    policy2 = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["x"], confidence=0.9, defer=False)),
        degrade_to_manual_on_failure=False,
    )
    assert policy2.degrade_to_manual_on_failure is False


def test_autopilot_retry_on_fail_property() -> None:
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["x"], confidence=0.9, defer=False)),
    )
    assert policy.autopilot_retry_on_fail is True

    policy2 = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["x"], confidence=0.9, defer=False)),
        autopilot_retry_on_fail=False,
    )
    assert policy2.autopilot_retry_on_fail is False


# ---- human-gate origins (IG-LOOP-015: veritas routes plan_mode_review /
# ---- rail_pause straight to the relay; force_manual_origins whitelist removed)


@pytest.mark.asyncio
async def test_plan_mode_review_uses_fallback_and_skips_veritas() -> None:
    """plan_mode_review is a structural human gate — veritas never runs."""
    calls: list[ClarificationRequest] = []

    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        calls.append(_req)
        return VeritasAnswerSchema(answers=["approved"], confidence=0.99, defer=False)

    fallback_answer = ClarificationAnswer(answers=("Approve", ""), source="human")
    fallback = _RecordingFallback(fallback_answer)
    policy = AutoClarificationPolicy(_veritas, interactive_fallback=fallback)
    request = _request(origin_node=ORIGIN_PLAN_MODE_REVIEW)
    ans = await policy.answer(request)
    assert ans is fallback_answer
    assert fallback.calls == [request]
    assert calls == []


@pytest.mark.asyncio
async def test_rail_pause_uses_fallback_and_skips_veritas() -> None:
    """rail_pause is a structural human gate — veritas never runs."""
    calls: list[ClarificationRequest] = []

    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        calls.append(_req)
        return VeritasAnswerSchema(answers=["ok"], confidence=0.99, defer=False)

    fallback_answer = ClarificationAnswer(answers=("Continue",), source="human")
    fallback = _RecordingFallback(fallback_answer)
    policy = AutoClarificationPolicy(_veritas, interactive_fallback=fallback)
    request = _request(origin_node=ORIGIN_RAIL_PAUSE)
    ans = await policy.answer(request)
    assert ans is fallback_answer
    assert calls == []


@pytest.mark.asyncio
async def test_coverage_gate_is_a_human_gate() -> None:
    """coverage_gate (direction choice) never reaches veritas (IG-SLP-017)."""
    calls: list[ClarificationRequest] = []

    async def _veritas(req: ClarificationRequest) -> VeritasAnswerSchema:
        calls.append(req)
        return VeritasAnswerSchema(answers=["go"], confidence=0.9, defer=False)

    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(_veritas, interactive_fallback=fallback)
    request = _request(origin_node=ORIGIN_COVERAGE_GATE)
    ans = await policy.answer(request)
    assert ans.source == "human"
    assert calls == []
    assert fallback.answer_calls == 1


@pytest.mark.asyncio
async def test_confident_veritas_is_proposed_to_an_attached_human() -> None:
    """With a human attached, a confident answer is a proposal, not a verdict."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(answers=["auth flows"], confidence=0.9, defer=False, rationale="r")
        ),
        interactive_fallback=fallback,
    )
    ans = await policy.answer(_request())
    assert ans.source == "veritas"  # the stub echoes the proposal
    assert fallback.upgrade_kwargs[0]["auto_answer"] == ("auth flows",)
    assert fallback.upgrade_kwargs[0]["auto_confidence"] == pytest.approx(0.9)
    assert fallback.upgrade_announces == [True]


@pytest.mark.asyncio
async def test_confirm_window_disabled_applies_veritas_immediately() -> None:
    """`auto_confirm_timeout_s=0` keeps the pre-IG-SLP-017 immediate apply."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(answers=["auth flows"], confidence=0.9, defer=False)
        ),
        interactive_fallback=fallback,
        confirm_timeout_s=0,
    )
    ans = await policy.answer(_request())
    assert ans.source == "veritas"
    assert fallback.upgrade_calls == 0


@pytest.mark.asyncio
async def test_low_confidence_veritas_degrades_to_human() -> None:
    """0.64 is below the 0.65 bar: the human decides."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["guess"], confidence=0.64, defer=False)),
        interactive_fallback=fallback,
    )
    ans = await policy.answer(_request())
    assert ans.source == "human"
    assert fallback.upgrade_calls == 1


@pytest.mark.asyncio
async def test_resume_replay_skips_veritas_and_consumes_human_answer() -> None:
    """A resume replay must NOT re-run veritas on an already-parked gate.

    Regression for the coverage-gate resume: the park happened because the
    request was waiting for the human; re-running the LLM on the resume turn
    answered the same question again (a wasted round trip) before degrading
    to the relay that consumes the recorded human answer anyway. With the
    fix, the resume replay delegates straight to the interactive fallback
    with ``announce=False`` (the TUI card already exists) and veritas never
    runs.
    """
    veritas_calls: list[ClarificationRequest] = []

    async def _veritas(req: ClarificationRequest) -> VeritasAnswerSchema:
        veritas_calls.append(req)
        return VeritasAnswerSchema(
            answers=[], confidence=0.0, defer=True, rationale="needs a human"
        )

    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(_veritas, interactive_fallback=fallback)
    request = _request(origin_node=ORIGIN_EXECUTE)
    request = replace(request, metadata={**request.metadata, "resume_turn": True})

    ans = await policy.answer(request)

    assert ans.source == "human"
    assert ans.answers == ("operator says X",)
    assert veritas_calls == []
    assert fallback.upgrade_calls == 1
    assert fallback.upgrade_announces == [False]  # no re-announce on resume replay


@pytest.mark.asyncio
async def test_resume_replay_without_fallback_still_runs_veritas() -> None:
    """No interactive fallback attached (autopilot) → veritas still determines.

    The resume short-circuit requires a human relay to consume the in-flight
    answer; without one there is nothing to consume, so the legacy veritas
    path applies.
    """
    calls: list[ClarificationRequest] = []

    async def _veritas(req: ClarificationRequest) -> VeritasAnswerSchema:
        calls.append(req)
        return VeritasAnswerSchema(answers=["go"], confidence=0.9, defer=False)

    policy = AutoClarificationPolicy(_veritas)
    request = _request(origin_node=ORIGIN_EXECUTE)
    request = replace(request, metadata={**request.metadata, "resume_turn": True})

    ans = await policy.answer(request)

    assert ans.source == "veritas"
    assert calls == [request]


@pytest.mark.asyncio
async def test_gate_deferred_proposal_is_forwarded_to_the_human() -> None:
    """A middleware proposal on the metadata is re-announced as a confirm window."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["never"], confidence=0.99)),
        interactive_fallback=fallback,
    )
    request = _request()
    request = replace(
        request,
        metadata={
            "gate_deferred": True,
            "gate_deferred_kind": "auto_confirm",
            "auto_answer": ["yes"],
            "auto_confidence": 0.8,
        },
    )
    ans = await policy.answer(request)
    assert ans.source == "veritas"  # the stub echoes the proposal
    assert fallback.upgrade_kwargs[0]["auto_answer"] == ("yes",)
    assert fallback.upgrade_kwargs[0]["auto_confidence"] == pytest.approx(0.8)
    assert fallback.upgrade_kwargs[0]["confirm_timeout_s"] == 10.0
    assert fallback.upgrade_announces == [True]


@pytest.mark.asyncio
async def test_gate_deferred_proposal_applies_without_a_human() -> None:
    """Nobody can confirm the proposal: the veritas answer stands."""
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["never"], confidence=0.99))
    )
    request = _request()
    request = replace(
        request,
        metadata={
            "gate_deferred": True,
            "gate_deferred_kind": "auto_confirm",
            "auto_answer": ["yes"],
            "auto_confidence": 0.8,
        },
    )
    ans = await policy.answer(request)
    assert ans.source == "veritas"
    assert ans.answers == ("yes",)
    assert ans.confidence == pytest.approx(0.8)


@pytest.mark.asyncio
async def test_human_gate_defers_without_fallback() -> None:
    """Human-gate origin without fallback now retries (autopilot default).
    Use autopilot_retry_on_fail=False to get the legacy hard defer."""

    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        raise AssertionError("veritas must not run for human-gate origins")

    policy = AutoClarificationPolicy(
        _veritas,
        autopilot_retry_on_fail=False,
    )
    request = _request(origin_node=ORIGIN_PLAN_MODE_REVIEW)
    with pytest.raises(ClarificationDeferredError) as exc_info:
        await policy.answer(request)
    assert "manual confirmation" in exc_info.value.reason
    assert exc_info.value.kind == "explicit"


@pytest.mark.asyncio
async def test_human_gate_autopilot_retry_without_fallback() -> None:
    """Human-gate origin in autopilot returns retry instead of hard defer."""

    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        raise AssertionError("veritas must not run for human-gate origins")

    policy = AutoClarificationPolicy(
        _veritas,
        autopilot_retry_on_fail=True,
    )
    request = _request(origin_node=ORIGIN_PLAN_MODE_REVIEW)
    ans = await policy.answer(request)
    assert ans.source == "retry"
    assert ans.answers[0].startswith("(no answer available")


@pytest.mark.asyncio
async def test_human_gate_does_not_affect_veritas_origins() -> None:
    """execute and coverage_gate still go through veritas."""
    policy = AutoClarificationPolicy(
        _veritas_returning(
            VeritasAnswerSchema(answers=["auth"], confidence=0.9, defer=False, rationale="ok")
        ),
    )
    ans = await policy.answer(_request(origin_node=ORIGIN_EXECUTE))
    assert ans.source == "veritas"
    assert ans.answers == ("auth",)


# ---- tool_approval routing (RFC-634: middleware-originated interrupts) ----


_APPROVAL_QUESTION: dict[str, Any] = {
    "question": "Approve run_command?",
    "header": "Approve run_command",
    "options": [
        {"label": "Approve", "description": ""},
        {"label": "Reject", "description": ""},
        {"label": "Approve & remember", "description": ""},
    ],
}


def _structured_tool_approval_request() -> ClarificationRequest:
    return replace(_tool_approval_request("pytest -xvs"), questions=(_APPROVAL_QUESTION,))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "label"),
    [("approve", "Approve"), ("deny", "Reject"), ("Approve & remember", "Approve & remember")],
)
async def test_tool_approval_proposes_the_veritas_decision(token: str, label: str) -> None:
    """With a human attached veritas decides and the human confirms (IG-SLP-017).

    The proposal is the card's option label so the surface can preselect it
    and the resumed answer compares verbatim.
    """
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=[token], confidence=0.9, defer=False)),
        interactive_fallback=fallback,
    )
    ans = await policy.answer(_structured_tool_approval_request())
    assert fallback.upgrade_kwargs[0]["auto_answer"] == (label,)
    assert fallback.upgrade_kwargs[0]["confirm_timeout_s"] == 10.0
    assert fallback.upgrade_announces == [True]
    assert ans.source == "veritas"


@pytest.mark.asyncio
async def test_tool_approval_unrecognized_veritas_answer_is_a_human_gate() -> None:
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["maybe"], confidence=0.95)),
        interactive_fallback=fallback,
    )
    await policy.answer(_structured_tool_approval_request())
    assert fallback.upgrade_kwargs == [{}]  # plain relay, no proposal


@pytest.mark.asyncio
async def test_tool_approval_never_applies_without_a_confirmation() -> None:
    """Window disabled with a human attached: plain human gate, never a grant."""
    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(
        _veritas_returning(VeritasAnswerSchema(answers=["approve"], confidence=0.99)),
        interactive_fallback=fallback,
        confirm_timeout_s=0,
    )
    ans = await policy.answer(_structured_tool_approval_request())
    assert fallback.upgrade_kwargs == [{}]
    assert ans.source == "human"


@pytest.mark.asyncio
async def test_tool_approval_resume_replay_skips_veritas() -> None:
    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        raise AssertionError("resume replay must not re-run veritas")

    fallback = _AnnounceFallback()
    policy = AutoClarificationPolicy(_veritas, interactive_fallback=fallback)
    request = replace(
        _structured_tool_approval_request(), metadata={"resume_turn": True, **_APPROVAL_META}
    )
    ans = await policy.answer(request)
    assert fallback.upgrade_announces == [False]
    assert ans.source == "human"


@pytest.mark.asyncio
async def test_tool_approval_autopilot_retry_without_fallback() -> None:
    """Headless (defensive) tool_approval: the middleware degrades safety
    escalations inline, so an interrupt here resolves to the retry sentinel."""

    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        raise AssertionError("veritas must not run for tool_approval origins")

    policy = AutoClarificationPolicy(_veritas)
    ans = await policy.answer(_tool_approval_request("curl https://example.com"))
    assert ans.source == "retry"
    assert ans.answers[0].startswith("(no answer available")


@pytest.mark.asyncio
async def test_tool_approval_autopilot_defer_when_retry_disabled() -> None:
    """Headless tool_approval with autopilot retry disabled hard-defers."""

    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        raise AssertionError("veritas must not run for tool_approval origins")

    policy = AutoClarificationPolicy(_veritas, autopilot_retry_on_fail=False)
    with pytest.raises(ClarificationDeferredError):
        await policy.answer(_tool_approval_request("curl https://example.com"))


# ---- tool_approval resume replay (no duplicate announce, loop f9c3) ----


@pytest.mark.asyncio
async def test_tool_approval_resume_turn_skips_reannounce() -> None:
    """Resume replay consumes the in-flight human answer without
    re-announcing (duplicate card)."""
    fallback = _AnnounceFallback()

    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        raise AssertionError("veritas must not run for tool_approval origins")

    policy = AutoClarificationPolicy(_veritas, interactive_fallback=fallback)
    base = _tool_approval_request("cd repo && rm -rf temp-x")
    request = replace(base, metadata={**base.metadata, "resume_turn": True})
    ans = await policy.answer(request)
    assert ans is fallback._answer  # noqa: SLF001
    assert fallback.upgrade_announces == [False]


# ---- gate_deferred resume replay (no duplicate announce, loop a47a) ----


@pytest.mark.asyncio
async def test_gate_deferred_resume_turn_skips_reannounce() -> None:
    """A gate-deferred clarification on resume must consume the in-flight
    human answer without re-announcing (loop a47a: the same ask_user
    question was re-issued to the operator on every resume turn)."""
    fallback = _AnnounceFallback()

    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        raise AssertionError("veritas must not re-run for gate_deferred requests")

    policy = AutoClarificationPolicy(_veritas, interactive_fallback=fallback)
    base = _request()
    request = replace(
        base,
        metadata={
            **base.metadata,
            "gate_deferred": True,
            "gate_deferred_kind": "explicit",
            "resume_turn": True,
        },
    )
    ans = await policy.answer(request)
    assert ans is fallback._answer  # noqa: SLF001
    assert fallback.upgrade_announces == [False]


@pytest.mark.asyncio
async def test_gate_deferred_first_turn_announces() -> None:
    """First-turn gate_deferred still announces (routes to human relay)."""
    fallback = _AnnounceFallback()

    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        raise AssertionError("veritas must not run for gate_deferred requests")

    policy = AutoClarificationPolicy(_veritas, interactive_fallback=fallback)
    base = _request()
    request = replace(
        base,
        metadata={**base.metadata, "gate_deferred": True, "gate_deferred_kind": "explicit"},
    )
    ans = await policy.answer(request)
    assert ans is fallback._answer  # noqa: SLF001
    assert fallback.upgrade_announces == [True]
