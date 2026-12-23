"""IG-812 park-integrity regression tests.

Covers the bf99 incident chain: a goal parked for an unanswered clarification
must not be completed (INV-1), an answered request must clear the sloop park
so later gates see a live status, the CE completion path refuses to complete
a parked CE goal, and the fallback CE goal creation seeds a description from
the loop's prior goal instead of creating an empty one.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch
from soothe.sloop.state.checkpoint import StrangeLoopCheckpoint
from soothe.sloop.state.execution_checkpoint import GoalIndexEntry
from soothe.sloop.state.sloop_manager import StrangeLoopStateManager
from soothe.sloop.state.status_vocabulary import map_ce_to_index_status
from soothe.sloop.stations.completion.finalize import _finalize_ce_goal_if_unparked
from soothe.sloop.stations.sidecars.await_user import node_await_clarification
from soothe.sloop.strange_loop import _latest_prior_goal_description

_PARKED_STATUS = map_ce_to_index_status("awaiting_clarification")
_LIVE_STATUS = map_ce_to_index_status("pending")


def _goal(*, status: str = "running") -> GoalIndexEntry:
    from datetime import UTC, datetime

    return GoalIndexEntry(
        goal_id="goal-0",
        status=status,  # type: ignore[arg-type]
        thread_id="loop-1",
        started_at=datetime.now(UTC),
        completed_at=None,
        duration_ms=0,
        tokens_used=0,
    )


def _manager(checkpoint: StrangeLoopCheckpoint) -> StrangeLoopStateManager:
    mgr = StrangeLoopStateManager(loop_id=checkpoint.loop_id)
    mgr._checkpoint = checkpoint  # type: ignore[attr-defined]
    mgr.save = AsyncMock()  # type: ignore[method-assign]
    return mgr


def _make_checkpoint(*, goal_status: str = "running") -> StrangeLoopCheckpoint:
    from datetime import UTC, datetime

    from soothe.sloop.state.checkpoint import ThreadHealthMetrics

    now = datetime.now(UTC)
    return StrangeLoopCheckpoint(
        loop_id="park-integrity-loop",
        current_thread_id="t",
        status="running",
        current_goal_index=0,
        goal_history=[_goal(status=goal_status)],
        thread_health_metrics=ThreadHealthMetrics(thread_id="t", last_updated=now),
        created_at=now,
        updated_at=now,
        execution_checkpoint={"iteration": 1, "loop_id": "park-integrity-loop", "thread_id": "t"},
    )


# ── F1: mark_goal_clarification_resolved ─────────────────────────────────


class TestMarkGoalClarificationResolved:
    async def test_parked_goal_returns_to_running(self) -> None:
        cp = _make_checkpoint(goal_status="awaiting_clarification")
        mgr = _manager(cp)
        await mgr.mark_goal_clarification_resolved(cp.goal_history[0], status=_LIVE_STATUS)
        assert cp.goal_history[0].status == "running"

    async def test_running_goal_is_untouched(self) -> None:
        cp = _make_checkpoint(goal_status="running")
        mgr = _manager(cp)
        await mgr.mark_goal_clarification_resolved(cp.goal_history[0], status=_LIVE_STATUS)
        assert cp.goal_history[0].status == "running"

    async def test_none_goal_record_is_a_noop(self) -> None:
        cp = _make_checkpoint(goal_status="awaiting_clarification")
        mgr = _manager(cp)
        await mgr.mark_goal_clarification_resolved(None, status=_LIVE_STATUS)
        assert cp.goal_history[0].status == "awaiting_clarification"


# ── INV-1: finalize_goal park gate ───────────────────────────────────────


class TestFinalizeGoalParkGate:
    async def test_finalize_refuses_parked_goal(self) -> None:
        """A goal awaiting an unanswered clarification is never completed."""
        cp = _make_checkpoint(goal_status="awaiting_clarification")
        mgr = _manager(cp)
        await mgr.finalize_goal(cp.goal_history[0])
        assert cp.goal_history[0].status == "awaiting_clarification"
        assert cp.goal_history[0].completed_at is None
        assert cp.status == "running"

    async def test_finalize_completes_unparked_goal(self) -> None:
        cp = _make_checkpoint(goal_status="running")
        mgr = _manager(cp)
        await mgr.finalize_goal(cp.goal_history[0])
        assert cp.goal_history[0].status == "completed"
        assert cp.goal_history[0].completed_at is not None

    async def test_park_then_answer_then_finalize_full_chain(self) -> None:
        """bf99 shape (corrected): park → answer clears → finalize completes."""
        cp = _make_checkpoint(goal_status="running")
        mgr = _manager(cp)
        goal = cp.goal_history[0]

        await mgr.mark_goal_awaiting_clarification(
            goal, status=_PARKED_STATUS, reason="coverage_gate"
        )
        assert goal.status == "awaiting_clarification"

        await mgr.mark_goal_clarification_resolved(goal, status=_LIVE_STATUS)
        assert goal.status == "running"

        await mgr.finalize_goal(goal)
        assert goal.status == "completed"


# ── G3: CE completion gate ───────────────────────────────────────────────


def _ce_stub(*, status: str | None) -> SimpleNamespace:
    ce = SimpleNamespace()
    if status is None:
        ce.get_goal = AsyncMock(return_value=None)
    else:
        ce.get_goal = AsyncMock(return_value=SimpleNamespace(status=status))
    ce.finalize_goal = AsyncMock()
    return ce


def _ctx_for_ce(ce: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(ce=ce, ce_goal_id="ce-goal-1")


class TestFinalizeCeGoalIfUnparked:
    async def test_refuses_parked_ce_goal(self) -> None:
        ce = _ce_stub(status="awaiting_clarification")
        await _finalize_ce_goal_if_unparked(_ctx_for_ce(ce))
        ce.finalize_goal.assert_not_awaited()

    async def test_completes_active_ce_goal(self) -> None:
        ce = _ce_stub(status="active")
        await _finalize_ce_goal_if_unparked(_ctx_for_ce(ce))
        ce.finalize_goal.assert_awaited_once_with("ce-goal-1", status="completed")

    async def test_missing_ce_goal_delegates(self) -> None:
        """No readable goal (lookup failed/absent): the existing call runs."""
        ce = _ce_stub(status=None)
        await _finalize_ce_goal_if_unparked(_ctx_for_ce(ce))
        ce.finalize_goal.assert_awaited_once_with("ce-goal-1", status="completed")

    async def test_none_ce_is_a_noop(self) -> None:
        await _finalize_ce_goal_if_unparked(SimpleNamespace(ce=None, ce_goal_id=None))


# ── T6: fallback CE goal description seed ────────────────────────────────


def _ce_goal_entry(
    *,
    goal_id: str,
    loop_id: str | None,
    description: str,
    updated_at: str = "2026-01-01T00:00:00",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=goal_id,
        assigned_loop_id=loop_id,
        description=description,
        updated_at=updated_at,
    )


class TestLatestPriorGoalDescription:
    async def test_seeds_from_latest_goal_for_loop(self) -> None:
        ce = SimpleNamespace(
            list_goals=AsyncMock(
                return_value=[
                    _ce_goal_entry(
                        goal_id="g-old",
                        loop_id="loop-1",
                        description="old request",
                        updated_at="2026-01-01T00:00:00",
                    ),
                    _ce_goal_entry(
                        goal_id="g-new",
                        loop_id="loop-1",
                        description="newest request",
                        updated_at="2026-02-01T00:00:00",
                    ),
                ]
            )
        )
        assert await _latest_prior_goal_description(ce, loop_id="loop-1") == "newest request"

    async def test_ignores_other_loops_and_empty_descriptions(self) -> None:
        ce = SimpleNamespace(
            list_goals=AsyncMock(
                return_value=[
                    _ce_goal_entry(goal_id="g-other", loop_id="loop-2", description="other"),
                    _ce_goal_entry(goal_id="g-empty", loop_id="loop-1", description="  "),
                ]
            )
        )
        assert await _latest_prior_goal_description(ce, loop_id="loop-1") == ""

    async def test_list_goals_failure_returns_empty(self) -> None:
        ce = SimpleNamespace(list_goals=AsyncMock(side_effect=RuntimeError("boom")))
        assert await _latest_prior_goal_description(ce, loop_id="loop-1") == ""


# ── F1 wiring: await_user clears the park when the policy answers ────────


_PENDING_REQUEST = {
    "questions": ("Deploy all 60 videos?",),
    "origin_node": "execute",
    "origin_interrupt_id": "execute:test-ask",
    "loop_state": {
        "goal_id": "goal-0",
        "goal_description": "download the case",
        "user_request": "download the case",
    },
    "metadata": {},
}


def _answer_ctx() -> SimpleNamespace:
    policy = SimpleNamespace(
        answer=AsyncMock(
            return_value=SimpleNamespace(
                defer=False,
                answers=["only 2-3 samples"],
                source="veritas",
                confidence=0.9,
            )
        )
    )
    state_manager = SimpleNamespace(
        mark_goal_awaiting_clarification=AsyncMock(),
        mark_goal_clarification_resolved=AsyncMock(),
    )
    goal_record = SimpleNamespace(goal_id="goal-0")

    async def _park(pending, *, reason=""):
        await state_manager.mark_goal_awaiting_clarification(goal_record, reason=reason)

    async def _resolve(answers):
        await state_manager.mark_goal_clarification_resolved(goal_record)
        return False

    return SimpleNamespace(
        relay=None,
        clarification_policy=policy,
        emit=AsyncMock(),
        ce=None,
        state_manager=state_manager,
        goal_record=goal_record,
        loop_state=SimpleNamespace(clarification_history=[]),
        park_for_clarification=_park,
        resolve_clarification=_resolve,
        scratch=LoopPhaseScratch(),
    )


class TestAwaitUserClearsParkOnAnswer:
    async def test_answer_calls_mark_goal_clarification_resolved(self) -> None:
        ctx = _answer_ctx()
        state = {"relay_state": {"inbox": [{"request": _PENDING_REQUEST}]}}
        result = await node_await_clarification(ctx, state)
        ctx.state_manager.mark_goal_clarification_resolved.assert_awaited_once_with(ctx.goal_record)
        history = result.get("clarification_history")
        assert history and history[0]["answers"] == ["only 2-3 samples"]
