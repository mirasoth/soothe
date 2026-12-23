"""Tests for the await_clarification graph node."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from soothe.sloop.clarification.auto import AutoClarificationPolicy
from soothe.sloop.clarification.protocol import (
    ClarificationAnswer,
    ClarificationDeferredError,
    ClarificationRequest,
    LoopStateView,
    request_to_state,
)
from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch
from soothe.sloop.relay.relay import LoopRelay
from soothe.sloop.relay.ticket import ResumeTicket, ticket_to_state
from soothe.sloop.stations.sidecars.await_user import (
    node_await_clarification,
)
from soothe.subagents.veritas.schemas import VeritasAnswerSchema


@dataclass
class _StubStateManager:
    """Stub state manager with loop_id for goal_unblocked event emission."""

    loop_id: str = "test-loop-123"
    mark_calls: list[tuple[Any, str]] = field(default_factory=list)
    resolve_calls: list[Any] = field(default_factory=list)

    async def mark_goal_awaiting_clarification(
        self, goal_record: Any, *, iteration: int = 0, reason: str = "clarification"
    ) -> None:
        self.mark_calls.append((goal_record, reason))

    async def mark_goal_clarification_resolved(self, goal_record: Any) -> None:
        self.resolve_calls.append(goal_record)


@dataclass
class _StubCtx:
    policy: Any = None
    emitted: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    parks: list[tuple[dict[str, Any], str]] = field(default_factory=list)
    resolve_parked: bool = False
    resolve_answers: list[list[str]] = field(default_factory=list)
    state_manager: _StubStateManager = field(default_factory=_StubStateManager)
    scratch: Any = field(default_factory=LoopPhaseScratch)
    clarification_resume_text: str | None = None
    clarification_resume_answers: list[str] | None = None
    clarification_handoff_answer: dict[str, Any] | None = None
    clarification_handoff_answer_step_ids: frozenset[str] | None = None
    ce: Any = None
    ce_goal_id: str | None = None
    goal_record: Any = None

    def __post_init__(self) -> None:
        self.relay: LoopRelay = LoopRelay(loop_id="test-loop-123", emit=self.emit)

    @property
    def clarification_policy(self) -> Any:
        return self.policy

    async def emit(self, name: str, payload: dict[str, Any]) -> None:
        self.emitted.append((name, payload))

    async def park_for_clarification(self, pending: dict[str, Any], *, reason: str = "") -> None:
        """Single-owner park: CE + checkpoint (RFC-SDK-003 §6)."""
        self.parks.append((pending, reason))
        if self.goal_record is not None:
            try:
                await self.state_manager.mark_goal_awaiting_clarification(
                    self.goal_record, reason=reason or "clarification"
                )
            except Exception:
                pass
        ce = self.ce
        goal_id = self.ce_goal_id
        if ce is None or not goal_id:
            return
        mark = getattr(ce, "mark_awaiting_clarification", None)
        if not callable(mark):
            return
        try:
            await mark(goal_id, pending, reason=reason)
        except Exception:
            pass

    async def resolve_clarification(self, answers: list[str]) -> bool:
        """Single-owner resolve: CE + checkpoint (RFC-SDK-003 §6)."""
        self.resolve_answers.append(list(answers))
        if self.goal_record is not None:
            try:
                await self.state_manager.mark_goal_clarification_resolved(self.goal_record)
            except Exception:
                pass
        return self.resolve_parked


def _loop_view() -> LoopStateView:
    return LoopStateView(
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
    )


def _pending_state(
    *,
    origin: str = "execute",
    interrupt_id: str = "i1",
    questions: tuple = ("What aspect to refine?",),
    step_id: str | None = None,
    thread_id: str | None = "t1",
    plan_path: str | None = None,
    plan_markdown: str | None = None,
) -> dict[str, Any]:
    """Build a relay_state-shaped state with one inbox entry."""
    req = ClarificationRequest(
        questions=questions,
        origin_node=origin,  # type: ignore[arg-type]
        origin_interrupt_id=interrupt_id,
        loop_state=_loop_view(),
    )
    entry: dict[str, Any] = {
        "request": request_to_state(req),
        "resume_ticket": ticket_to_state(ResumeTicket(thread_id=thread_id, step_id=step_id)),
        "step_id": step_id,
    }
    if plan_path:
        entry["request"]["plan_path"] = plan_path
    if plan_markdown:
        entry["request"]["plan_markdown"] = plan_markdown
    return {
        "relay_state": {
            "inbox": [entry],
            "active_origin": origin,
            "answers": [],
        }
    }


class _InteractivePolicyStub:
    def __init__(self, answer: ClarificationAnswer) -> None:
        self._answer = answer

    async def answer(self, _request: ClarificationRequest) -> ClarificationAnswer:
        return self._answer


class _AutoPolicyStub(AutoClarificationPolicy):
    """Auto-policy stub overriding `answer` so no real veritas call runs.

    Subclasses `AutoClarificationPolicy` so `_mode_for_policy`'s isinstance
    check recognizes it as auto."""

    def __init__(self, *, raises: ClarificationDeferredError | None = None) -> None:
        async def _stub_veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
            return VeritasAnswerSchema(answers=["x"], confidence=0.9, defer=False)

        super().__init__(_stub_veritas)
        self._raises = raises

    async def answer(self, request: ClarificationRequest) -> ClarificationAnswer:
        if self._raises is not None:
            raise self._raises
        return ClarificationAnswer(answers=("x",), source="veritas", confidence=0.9)


async def test_success_writes_answer_and_clears_pending() -> None:
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("auth flows",), source="human"))
    ctx = _StubCtx(policy=policy)
    state = _pending_state()

    result = await node_await_clarification(ctx, state)

    # ``pending_clarification`` survives the answer write so the
    # originating node can pair the request (carrying ``origin_interrupt_id``)
    # with the answer on re-entry. The originating node clears both channels.
    assert result["relay_state"]["answers"][0]["answer"]["answers"] == ["auth flows"]
    assert result["relay_state"]["answers"][0]["answer"]["source"] == "human"
    names = [n for n, _ in ctx.emitted]
    # Short names — the runner dispatch wraps them into the
    # ``soothe.loop.clarification.*`` wire events before yielding.
    assert "clarification_requested" in names
    assert "clarification_answered" in names
    # RFC-SDK-003 §6: the interactive first-shot now parks via
    # LoopRuntimeContext.park_for_clarification so CE GoalNode.status is marked
    # awaiting_clarification — the resume can then thread the answer.
    assert len(ctx.parks) == 1
    # Interactive first-shot (no CE park to resolve) must not emit a fake goal_unblocked.
    assert not any(n == "goal_unblocked" for n, _ in ctx.emitted)


async def test_success_emits_goal_unblocked_when_ce_park_resolved() -> None:
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("auth flows",), source="human"))
    ctx = _StubCtx(policy=policy, resolve_parked=True)

    await node_await_clarification(ctx, _pending_state())

    unblocked_payloads = [p for n, p in ctx.emitted if n == "goal_unblocked"]
    assert len(unblocked_payloads) == 1
    assert unblocked_payloads[0]["goal_id"] == "g"
    assert unblocked_payloads[0]["old_status"] == "awaiting_clarification"
    assert unblocked_payloads[0]["new_status"] == "pending"
    assert ctx.resolve_answers == [["auth flows"]]


async def test_deferred_parks_and_keeps_pending() -> None:
    req = ClarificationRequest(
        questions=("What aspect to refine?",),
        origin_node="execute",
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
    policy = _AutoPolicyStub(
        raises=ClarificationDeferredError("low confidence", req, kind="low_confidence")
    )
    ctx = _StubCtx(policy=policy)

    result = await node_await_clarification(ctx, _pending_state())

    assert result["last_outcome"] == "deferred"
    # Keep graph pending (do not clear); only clear the answer records.
    assert result["relay_state"].get("answers") == []
    # RFC-SDK-003 §6: the non-resume path parks via
    # LoopRuntimeContext.park_for_clarification, then the defer raises and
    # _hard_defer parks again (idempotent). Both parks are for the same goal —
    # the second refreshes the pending payload.
    assert len(ctx.parks) == 2
    assert ctx.parks[1][1] == "low confidence"
    deferred_payloads = [p for n, p in ctx.emitted if n == "clarification_deferred"]
    assert len(deferred_payloads) == 1
    assert deferred_payloads[0]["defer_kind"] == "low_confidence"
    assert deferred_payloads[0]["reason"] == "low confidence"


async def test_answer_defer_true_parks() -> None:
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human", defer=True))
    ctx = _StubCtx(policy=policy)
    result = await node_await_clarification(ctx, _pending_state())
    assert result["last_outcome"] == "deferred"
    assert result["relay_state"].get("answers") == []
    # RFC-SDK-003 §6: non-resume park + hard-defer park (idempotent).
    assert len(ctx.parks) == 2
    assert any(n == "clarification_deferred" for n, _ in ctx.emitted)


async def test_park_clears_iteration_timer() -> None:
    """Parked wall time must not bill to the goal: the resumed execute
    re-stamps the iteration timer fresh."""
    ctx = _StubCtx(
        policy=_InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    )
    ctx.scratch.iteration_perf_start = 123.456

    await node_await_clarification(ctx, _pending_state())

    assert ctx.scratch.iteration_perf_start is None


async def test_defer_persists_ce_before_graph_ends() -> None:
    """The park path must save the CE: execute→await_user skips
    record_iteration, the only other CE save. Without the save the step DAG
    is lost and the resume turn fatals in root_eval."""

    class _SaveTrackingCE:
        def __init__(self) -> None:
            self.saves = 0

        async def save(self) -> None:
            self.saves += 1

    ce = _SaveTrackingCE()
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human", defer=True))
    ctx = _StubCtx(policy=policy, ce=ce, ce_goal_id="g1")

    await node_await_clarification(ctx, _pending_state())

    # Once before the interrupt pause, once on the defer park.
    assert ce.saves == 2


async def test_interactive_pause_persists_ce_before_interrupt() -> None:
    """The interactive policy pauses on a LangGraph interrupt inside
    ``policy.answer`` — the CE (dispatch's step DAG) must be saved before
    that pause or the resume loads an empty DAG."""

    class _SaveTrackingCE:
        def __init__(self) -> None:
            self.saves = 0

        async def save(self) -> None:
            self.saves += 1

    ce = _SaveTrackingCE()
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("auth flows",), source="human"))
    ctx = _StubCtx(policy=policy, ce=ce, ce_goal_id="g1")

    result = await node_await_clarification(ctx, _pending_state())

    assert ce.saves == 1
    assert result["relay_state"]["answers"]


async def test_resume_turn_skips_pre_pause_ce_save() -> None:
    """On the resume turn the interrupt returns immediately; the CE was
    saved at the pause and again after goal re-activation, so no extra
    pre-pause save is needed."""

    class _SaveTrackingCE:
        def __init__(self) -> None:
            self.saves = 0

        async def save(self) -> None:
            self.saves += 1

    ce = _SaveTrackingCE()
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    ctx = _StubCtx(
        policy=policy,
        ce=ce,
        ce_goal_id="g1",
        clarification_resume_answers=["x"],
    )

    result = await node_await_clarification(ctx, _pending_state())

    assert ce.saves == 0
    assert result["relay_state"]["answers"]


@pytest.mark.parametrize(
    "kind",
    ["explicit", "low_confidence", "structured_output_failed", "answer_was_question"],
)
async def test_deferred_event_carries_defer_kind(kind: str) -> None:
    req = ClarificationRequest(
        questions=("Q?",),
        origin_node="execute",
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
    policy = _AutoPolicyStub(
        raises=ClarificationDeferredError("reason", req, kind=kind)  # type: ignore[arg-type]
    )
    ctx = _StubCtx(policy=policy)
    await node_await_clarification(ctx, _pending_state())
    payload = next(p for n, p in ctx.emitted if n == "clarification_deferred")
    assert payload["defer_kind"] == kind


async def test_no_pending_clarification_is_noop() -> None:
    ctx = _StubCtx(
        policy=_InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    )
    result = await node_await_clarification(ctx, {})
    assert result == {"relay_state": {}}
    assert ctx.emitted == []


async def test_missing_policy_defers() -> None:
    ctx = _StubCtx(policy=None)
    result = await node_await_clarification(ctx, _pending_state())
    assert result["last_outcome"] == "deferred"
    assert len(ctx.parks) == 1
    assert ctx.parks[0][1] == "no clarification policy configured"
    assert result["relay_state"].get("answers") == []


async def test_malformed_pending_returns_fatal() -> None:
    ctx = _StubCtx(
        policy=_InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    )
    result = await node_await_clarification(
        ctx,
        {
            "relay_state": {
                "inbox": [
                    {"request": {"origin_node": "garbage", "questions": []}, "resume_ticket": {}}
                ],
                "answers": [],
            }
        },
    )
    assert result["last_outcome"] == "fatal"


@pytest.mark.parametrize(
    "policy_factory,expected_mode",
    [
        (
            lambda: _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human")),
            "manual",
        ),
        (lambda: _AutoPolicyStub(), "auto"),
    ],
)
async def test_mode_derived_from_policy_class(policy_factory: Any, expected_mode: str) -> None:
    ctx = _StubCtx(policy=policy_factory())
    await node_await_clarification(ctx, _pending_state())
    requested = [p for n, p in ctx.emitted if n == "clarification_requested"]
    assert len(requested) == 1
    assert requested[0]["mode"] == expected_mode


def _two_entry_state(*, follower_thread: str = "t1") -> dict[str, Any]:
    """relay_state with two inbox entries; head `i1` and follower `i2`."""
    head_req = ClarificationRequest(
        questions=("Head question?",),
        origin_node="execute",
        origin_interrupt_id="i1",
        loop_state=_loop_view(),
    )
    follower_req = ClarificationRequest(
        questions=("Follower question?",),
        origin_node="execute",
        origin_interrupt_id="i2",
        loop_state=_loop_view(),
    )
    return {
        "relay_state": {
            "inbox": [
                {
                    "request": request_to_state(head_req),
                    "resume_ticket": ticket_to_state(ResumeTicket(thread_id="t1", step_id="s1")),
                    "step_id": "s1",
                },
                {
                    "request": request_to_state(follower_req),
                    "resume_ticket": ticket_to_state(
                        ResumeTicket(thread_id=follower_thread, step_id="s1")
                    ),
                    "step_id": "s1",
                },
            ],
            "active_origin": "execute",
            "answers": [],
        }
    }


class _HeadOnlyPolicyStub:
    """Answers the head request; the station resolves one request per visit."""

    async def answer(self, _request: ClarificationRequest) -> ClarificationAnswer:
        return ClarificationAnswer(answers=("head answered",), source="human")


async def test_station_resolves_one_request_per_visit() -> None:
    """The static pre-filter is gone (the inline gates resolve
    deterministic verdicts before any interrupt), so a same-thread follower
    is no longer batched — it stays queued for its own visit."""
    ctx = _StubCtx(policy=_HeadOnlyPolicyStub())

    result = await node_await_clarification(ctx, _two_entry_state())

    records = result["relay_state"]["answers"]
    assert [r["interrupt_id"] for r in records] == ["i1"]
    assert records[0]["answer"]["answers"] == ["head answered"]
    # Both entries remain in the inbox — the follower gets its own turn.
    assert len(result["relay_state"]["inbox"]) == 2


async def test_follower_on_other_thread_stays_queued() -> None:
    """A different thread's resume is its own Command on its own fork."""
    ctx = _StubCtx(policy=_HeadOnlyPolicyStub())

    result = await node_await_clarification(ctx, _two_entry_state(follower_thread="t2"))

    records = result["relay_state"]["answers"]
    assert [r["interrupt_id"] for r in records] == ["i1"]


async def test_plan_mode_review_emit_includes_plan_payload() -> None:
    from soothe.sloop.clarification.origins import ORIGIN_PLAN_MODE_REVIEW
    from soothe.sloop.plans.plan_mode_review import _PLAN_MODE_REVIEW_QUESTIONS

    ctx = _StubCtx(
        policy=_InteractivePolicyStub(ClarificationAnswer(answers=("Approve", ""), source="human"))
    )
    ctx.scratch = type(  # type: ignore[attr-defined]
        "Scratch",
        (),
        {
            "plan_draft_path": "/ws/.soothe/plans/demo.md",
            "plan_draft_markdown": "# Plan\n\nBody.\n",
        },
    )()
    await node_await_clarification(
        ctx,
        _pending_state(
            origin=ORIGIN_PLAN_MODE_REVIEW,
            interrupt_id="plan-mode-review:abc",
            questions=_PLAN_MODE_REVIEW_QUESTIONS,
        ),
    )
    requested = [p for n, p in ctx.emitted if n == "clarification_requested"]
    assert len(requested) == 1
    assert requested[0]["plan_path"] == "/ws/.soothe/plans/demo.md"
    assert requested[0]["plan_markdown"].startswith("# Plan")
    assert requested[0]["questions"] == list(_PLAN_MODE_REVIEW_QUESTIONS)


def _plan_review_pending(
    *,
    plan_path: str = "/ws/.soothe/plans/demo.md",
    plan_markdown: str = "# Plan\n",
) -> dict[str, Any]:
    from soothe.sloop.clarification.origins import ORIGIN_PLAN_MODE_REVIEW
    from soothe.sloop.plans.plan_mode_review import _PLAN_MODE_REVIEW_QUESTIONS

    return _pending_state(
        origin=ORIGIN_PLAN_MODE_REVIEW,
        interrupt_id="plan-mode-review:abc",
        questions=_PLAN_MODE_REVIEW_QUESTIONS,
        plan_path=plan_path,
        plan_markdown=plan_markdown,
    )


async def test_resume_turn_skips_clarification_requested_reemit() -> None:
    """A plan-review resume must not remount an empty widget."""
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("Reject", ""), source="human"))
    ctx = _StubCtx(policy=policy, clarification_resume_answers=["Reject", ""])
    await node_await_clarification(ctx, _plan_review_pending())
    assert not any(n == "clarification_requested" for n, _ in ctx.emitted)
    assert any(n == "clarification_answered" for n, _ in ctx.emitted)
    # Sticky resume inputs must be consumed so a later park can re-announce.
    assert ctx.clarification_resume_answers is None
    assert ctx.clarification_resume_text is None


async def test_resume_execute_answer_stashed_for_follow_on() -> None:
    """A consumed execute-origin human answer is stashed for the follow-on mint.

    Loop d03a regression: the operator's "Approve & implement" reply resolved a
    parked mid-step ask, the goal finalized without dispatching new work, and
    the directive was silently dropped. The stash is what
    ``node_goal_completion`` reads to mint the user-confirmed follow-on
    handoff; without a CE the step snapshot is empty.
    """
    policy = _InteractivePolicyStub(
        ClarificationAnswer(answers=("Approve & implement (Recommended)", ""), source="human")
    )
    ctx = _StubCtx(
        policy=policy,
        clarification_resume_answers=["Approve & implement (Recommended)", ""],
    )
    await node_await_clarification(ctx, _pending_state(origin="execute"))
    assert ctx.clarification_handoff_answer == {
        "questions": ["What aspect to refine?"],
        "answers": ["Approve & implement (Recommended)", ""],
    }
    assert ctx.clarification_handoff_answer_step_ids == frozenset()
    assert ctx.clarification_resume_answers is None
    assert ctx.clarification_resume_text is None


async def test_resume_execute_answer_snapshots_goal_step_ids() -> None:
    """The stash expires at DISPATCH claims beyond the answer-time snapshot.

    Loop 92ec regression: the goal kept executing new steps after the answer
    and completed with the work performed; a snapshot-less stash minted a
    stale follow-on handoff, so the client follow-up bar offered to re-run
    the already-performed directive after goal completion.
    """
    policy = _InteractivePolicyStub(
        ClarificationAnswer(answers=("Approve & implement",), source="human")
    )
    goal = SimpleNamespace(steps=SimpleNamespace(nodes={"FMF-01": object()}))
    ce = SimpleNamespace(get_goal=AsyncMock(return_value=goal))
    ctx = _StubCtx(
        policy=policy,
        clarification_resume_answers=["Approve & implement"],
    )
    ctx.ce = ce
    ctx.ce_goal_id = "g1"
    await node_await_clarification(ctx, _pending_state(origin="execute"))
    assert ctx.clarification_handoff_answer is not None
    assert ctx.clarification_handoff_answer_step_ids == frozenset({"FMF-01"})


async def test_resume_stash_skips_veritas_source() -> None:
    """A veritas fallback is a guess, not an operator directive — no handoff."""
    policy = _InteractivePolicyStub(
        ClarificationAnswer(answers=("auto answer",), source="veritas", confidence=0.9)
    )
    ctx = _StubCtx(policy=policy, clarification_resume_answers=["auto answer"])
    await node_await_clarification(ctx, _pending_state(origin="execute"))
    assert ctx.clarification_handoff_answer is None


async def test_resume_stash_skips_plan_review_origin() -> None:
    """Plan-review answers own their follow-on path; no ask-verdict stash."""
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("Approve", ""), source="human"))
    ctx = _StubCtx(policy=policy, clarification_resume_answers=["Approve", ""])
    await node_await_clarification(ctx, _plan_review_pending())
    assert ctx.clarification_handoff_answer is None


async def test_second_park_after_resume_reemits_clarification_requested() -> None:
    """Planner rewrite after Refine must remount plan review (loop 6580)."""
    first_policy = _InteractivePolicyStub(
        ClarificationAnswer(answers=("Refine", "Show unified mental model"), source="human")
    )
    ctx = _StubCtx(
        policy=first_policy,
        clarification_resume_answers=["Refine", "Show unified mental model"],
        clarification_resume_text="Plan review: Refine",
    )
    ctx.scratch = type(  # type: ignore[attr-defined]
        "Scratch",
        (),
        {
            "plan_draft_path": "/ws/.soothe/plans/v1.md",
            "plan_draft_markdown": "# Plan v1\n",
        },
    )()

    await node_await_clarification(
        ctx,
        _plan_review_pending(plan_path="/ws/.soothe/plans/v1.md", plan_markdown="# Plan v1\n"),
    )
    assert not any(n == "clarification_requested" for n, _ in ctx.emitted)
    assert ctx.clarification_resume_answers is None

    # Same graph turn: planner produced a new reviewable draft.
    ctx.emitted.clear()
    ctx.policy = _InteractivePolicyStub(
        ClarificationAnswer(answers=("Approve", ""), source="human")
    )
    ctx.scratch = type(  # type: ignore[attr-defined]
        "Scratch",
        (),
        {
            "plan_draft_path": "/ws/.soothe/plans/v2.md",
            "plan_draft_markdown": "# Plan v2\n\nUnified model.\n",
        },
    )()
    await node_await_clarification(
        ctx,
        _plan_review_pending(
            plan_path="/ws/.soothe/plans/v2.md", plan_markdown="# Plan v2\n\nUnified model.\n"
        ),
    )
    requested = [p for n, p in ctx.emitted if n == "clarification_requested"]
    assert len(requested) == 1
    assert requested[0]["plan_path"] == "/ws/.soothe/plans/v2.md"
    assert "Unified model" in requested[0]["plan_markdown"]
    assert any(n == "clarification_answered" for n, _ in ctx.emitted)


async def test_clarification_requested_forwards_step_id_from_resume_ticket() -> None:
    """The paused step id is forwarded so the TUI can show 'awaiting answer'."""
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    ctx = _StubCtx(policy=policy)
    state = _pending_state(step_id="step-01", thread_id="t1")
    await node_await_clarification(ctx, state)
    requested = [p for n, p in ctx.emitted if n == "clarification_requested"]
    assert len(requested) == 1
    assert requested[0]["step_id"] == "step-01"


async def test_clarification_requested_step_id_empty_without_resume_ticket() -> None:
    """No resume_ticket → step_id is empty (non-step origins)."""
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    ctx = _StubCtx(policy=policy)
    await node_await_clarification(ctx, _pending_state(step_id=None, thread_id=None))
    requested = [p for n, p in ctx.emitted if n == "clarification_requested"]
    assert len(requested) == 1
    assert requested[0].get("step_id", "") == ""


async def test_first_turn_marks_goal_parked_for_clarification() -> None:
    """The first-turn pause marks the goal index as `awaiting_clarification`."""
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    goal_record = type("Goal", (), {"goal_id": "g-park"})()
    ctx = _StubCtx(policy=policy, goal_record=goal_record)

    await node_await_clarification(ctx, _pending_state())

    assert len(ctx.state_manager.mark_calls) == 1
    marked_goal, reason = ctx.state_manager.mark_calls[0]
    assert marked_goal is goal_record
    assert reason == "execute"  # carries the clarification origin node


async def test_first_turn_mark_failure_does_not_break_park() -> None:
    """A mark failure must not abort the clarification flow — the mark is
    best-effort, like the CE save."""

    class _BoomStateManager(_StubStateManager):
        async def mark_goal_awaiting_clarification(
            self, goal_record: Any, *, iteration: int = 0, reason: str = "clarification"
        ) -> None:
            raise RuntimeError("db unavailable")

    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    ctx = _StubCtx(
        policy=policy,
        state_manager=_BoomStateManager(),
        goal_record=type("Goal", (), {"goal_id": "g"})(),
    )

    result = await node_await_clarification(ctx, _pending_state())  # must not raise
    assert result["relay_state"]["answers"]


async def test_resume_turn_does_not_remark_goal_parked() -> None:
    """On the resume turn the goal is already parked; do not re-mark."""
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    goal_record = type("Goal", (), {"goal_id": "g-resume"})()
    ctx = _StubCtx(
        policy=policy,
        goal_record=goal_record,
        clarification_resume_answers=["x"],
    )

    await node_await_clarification(ctx, _pending_state())

    assert ctx.state_manager.mark_calls == []  # no first-turn mark on resume


async def test_first_turn_parks_ce_goal_for_clarification() -> None:
    """Regression (loop 6e19): the interactive interrupt path must also
    park the CE goal — not just the StrangeLoop checkpoint — so the
    clarification resume can find it in ``awaiting_clarification`` status
    and thread the user's answer via ``answer_clarification``.

    Without the CE mark the goal stays ``active``; the resume skips
    ``answer_clarification`` (strange_loop.py:798) and silently drops the
    answer, so the next EVAL step re-asks the same question.
    """

    class _CEParkTracker:
        def __init__(self) -> None:
            self.marks: list[tuple[str, dict[str, Any], str]] = []

        async def save(self) -> None:
            pass

        async def mark_awaiting_clarification(
            self, goal_id: str, pending: dict[str, Any], *, reason: str = ""
        ) -> None:
            self.marks.append((goal_id, pending, reason))

    ce = _CEParkTracker()
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    goal_record = type("Goal", (), {"goal_id": "g-park"})()
    ctx = _StubCtx(policy=policy, ce=ce, ce_goal_id="g1", goal_record=goal_record)

    await node_await_clarification(ctx, _pending_state())

    assert len(ce.marks) == 1
    assert ce.marks[0][0] == "g1"
    assert ce.marks[0][2] == "execute"  # carries the clarification origin node


async def test_first_turn_without_goal_record_skips_mark_safely() -> None:
    """A run with no `goal_record` skips the mark without error."""
    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("x",), source="human"))
    ctx = _StubCtx(policy=policy)  # goal_record defaults to None

    result = await node_await_clarification(ctx, _pending_state())
    assert result["relay_state"]["answers"]
    assert ctx.state_manager.mark_calls == []


async def test_answered_event_carries_the_answers_for_surface_cleanup() -> None:
    """IG-816: a surface holding an un-submitted card can close it from the
    answered event alone (the original 'awaiting your answer' stale-card bug)."""
    policy = _InteractivePolicyStub(
        ClarificationAnswer(answers=("auth flows",), source="veritas", confidence=0.8)
    )
    ctx = _StubCtx(policy=policy)

    await node_await_clarification(ctx, _pending_state())

    answered = [p for n, p in ctx.emitted if n == "clarification_answered"]
    assert len(answered) == 1
    assert answered[0]["answers"] == ["auth flows"]
    assert answered[0]["questions"] == ["What aspect to refine?"]
    assert answered[0]["origin_node"] == "execute"
    assert answered[0]["gate"] == "auto_confirm"  # execute origin under a human
    assert answered[0]["source"] == "veritas"


def _prior_directive_entry() -> dict[str, Any]:
    return {
        "questions": ["Cleanse before committing?"],
        "answers": ["Cleanse then commit"],
        "source": "human",
        "confidence": None,
        "directive_ids": ["H1"],
    }


async def test_resume_turn_appends_to_channel_history_without_clobber() -> None:
    """Regression: the resume turn must append to the channel
    history, not rebuild from the fresh per-run in-memory state — otherwise
    the first directive vanishes and H1 flips meaning mid-goal."""
    from soothe.sloop.clarification.directive_history import human_directive_ids

    policy = _InteractivePolicyStub(
        ClarificationAnswer(answers=("No, just verify",), source="human")
    )
    ctx = _StubCtx(policy=policy, clarification_resume_answers=["No, just verify"])
    state = _pending_state(questions=("Cleanse again before verifying?",))
    state["clarification_history"] = [_prior_directive_entry()]

    result = await node_await_clarification(ctx, state)

    history = result["clarification_history"]
    assert len(history) == 2
    assert history[0]["answers"] == ["Cleanse then commit"]
    assert history[1]["answers"] == ["No, just verify"]
    # Stable ids: the prior answer keeps H1, the new answer gets H2.
    assert human_directive_ids(history) == ["H1", "H2"]


async def test_channel_missing_falls_back_to_in_memory_history() -> None:
    """Without a channel value the in-memory state is still the base."""
    from soothe.sloop.clarification.directive_history import human_directive_ids

    policy = _InteractivePolicyStub(ClarificationAnswer(answers=("second answer",), source="human"))
    ctx = _StubCtx(policy=policy)
    ctx.loop_state = SimpleNamespace(clarification_history=[_prior_directive_entry()])
    state = _pending_state()

    result = await node_await_clarification(ctx, state)

    history = result["clarification_history"]
    assert len(history) == 2
    assert human_directive_ids(history) == ["H1", "H2"]
    # Same-turn readers see the mirror on the in-memory state.
    assert len(ctx.loop_state.clarification_history) == 2
