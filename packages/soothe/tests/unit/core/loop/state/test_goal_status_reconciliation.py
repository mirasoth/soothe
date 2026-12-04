"""Tests for goal status reconciliation (RFC-SDK-003 §6).

CE ``GoalNode.status`` is the sole source of truth; checkpoint
``GoalIndexEntry.status`` is a derived read-through cache.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
from soothe.sloop.state.execution_checkpoint import GoalIndexEntry
from soothe.sloop.state.status_vocabulary import (
    map_ce_to_index_status,
)


class TestStatusMapper:
    @pytest.mark.parametrize(
        ("ce_status", "expected"),
        [
            ("pending", "running"),
            ("active", "running"),
            ("awaiting_clarification", "awaiting_clarification"),
            ("completed", "completed"),
            ("failed", "failed"),
            ("suspended", "interrupted"),
            ("blocked", "interrupted"),
            ("cancelled", "cancelled"),
            ("validated", "completed"),
        ],
    )
    def test_map_ce_to_index_status(self, ce_status: str, expected: str) -> None:
        assert map_ce_to_index_status(ce_status) == expected

    def test_unknown_status_defaults_to_running(self) -> None:
        assert map_ce_to_index_status("unknown") == "running"


def _goal_entry(*, status: str = "running", goal_id: str = "g1") -> GoalIndexEntry:
    return GoalIndexEntry(
        goal_id=goal_id,
        status=status,  # type: ignore[arg-type]
        thread_id="t1",
        started_at=datetime.now(UTC),
        completed_at=None,
        duration_ms=0,
        tokens_used=0,
    )


def _ce_goal(*, goal_id: str = "g1", status: str = "active") -> Any:
    return SimpleNamespace(id=goal_id, status=status)


class TestReconcileGoalIndexFromCE:
    def test_reconcile_drifted_active_to_running(self) -> None:
        """CE says active, checkpoint says interrupted → reconcile to running."""
        from soothe.sloop.strange_loop import _reconcile_goal_index_from_ce

        checkpoint = SimpleNamespace(goal_history=[_goal_entry(status="interrupted", goal_id="g1")])
        ce = SimpleNamespace(get_all_goals=lambda: [_ce_goal(status="active")])

        _reconcile_goal_index_from_ce(checkpoint, ce)

        assert checkpoint.goal_history[0].status == "running"

    def test_reconcile_drifted_awaiting_clarification(self) -> None:
        """CE says active, checkpoint says awaiting_clarification → reconcile."""
        from soothe.sloop.strange_loop import _reconcile_goal_index_from_ce

        checkpoint = SimpleNamespace(goal_history=[_goal_entry(status="awaiting_clarification")])
        ce = SimpleNamespace(get_all_goals=lambda: [_ce_goal(status="active")])

        _reconcile_goal_index_from_ce(checkpoint, ce)

        assert checkpoint.goal_history[0].status == "running"

    def test_no_reconcile_for_terminal_goals(self) -> None:
        """Terminal goals (completed/failed/cancelled) are not reconciled."""
        from soothe.sloop.strange_loop import _reconcile_goal_index_from_ce

        checkpoint = SimpleNamespace(goal_history=[_goal_entry(status="completed")])
        ce = SimpleNamespace(get_all_goals=lambda: [_ce_goal(status="active")])

        _reconcile_goal_index_from_ce(checkpoint, ce)

        assert checkpoint.goal_history[0].status == "completed"

    def test_no_reconcile_when_ce_goal_missing(self) -> None:
        """Checkpoint goal not in CE → skip (no CE status to reconcile from)."""
        from soothe.sloop.strange_loop import _reconcile_goal_index_from_ce

        checkpoint = SimpleNamespace(
            goal_history=[_goal_entry(status="running", goal_id="missing")]
        )
        ce = SimpleNamespace(get_all_goals=lambda: [_ce_goal(goal_id="other")])

        _reconcile_goal_index_from_ce(checkpoint, ce)

        assert checkpoint.goal_history[0].status == "running"

    def test_reconcile_none_checkpoint(self) -> None:
        """None checkpoint → no-op."""
        from soothe.sloop.strange_loop import _reconcile_goal_index_from_ce

        _reconcile_goal_index_from_ce(None, SimpleNamespace(get_all_goals=lambda: []))

    def test_reconcile_suspended_to_interrupted(self) -> None:
        """CE suspended → checkpoint interrupted."""
        from soothe.sloop.strange_loop import _reconcile_goal_index_from_ce

        checkpoint = SimpleNamespace(goal_history=[_goal_entry(status="running")])
        ce = SimpleNamespace(get_all_goals=lambda: [_ce_goal(status="suspended")])

        _reconcile_goal_index_from_ce(checkpoint, ce)

        assert checkpoint.goal_history[0].status == "interrupted"

    def test_reconcile_returns_changed_count(self) -> None:
        """The helper reports how many entries changed so the caller persists."""
        from soothe.sloop.strange_loop import _reconcile_goal_index_from_ce

        checkpoint = SimpleNamespace(
            goal_history=[
                _goal_entry(status="interrupted", goal_id="g1"),
                _goal_entry(status="completed", goal_id="g2"),
            ]
        )
        ce = SimpleNamespace(
            get_all_goals=lambda: [
                _ce_goal(goal_id="g1", status="active"),
                _ce_goal(goal_id="g2", status="active"),
            ]
        )

        assert _reconcile_goal_index_from_ce(checkpoint, ce) == 1
        assert _reconcile_goal_index_from_ce(checkpoint, ce) == 0


def _park_ctx(
    *,
    ce_mark_side_effect: Exception | None = None,
    checkpoint_side_effect: Exception | None = None,
) -> tuple[LoopRuntimeContext, AsyncMock, AsyncMock, Any]:
    """Build a minimal `LoopRuntimeContext` for the park failure-injection tests."""
    ce_mark = AsyncMock(
        return_value=SimpleNamespace(status="awaiting_clarification"),
        side_effect=ce_mark_side_effect,
    )
    ce = SimpleNamespace(mark_awaiting_clarification=ce_mark)
    checkpoint_mark = AsyncMock(side_effect=checkpoint_side_effect)
    state_manager = SimpleNamespace(mark_goal_awaiting_clarification=checkpoint_mark)
    ctx = LoopRuntimeContext(
        strange_loop=SimpleNamespace(),
        state_manager=state_manager,
        plan_manager=None,
        checkpoint=SimpleNamespace(),
        goal_record=SimpleNamespace(goal_id="g1"),
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=SimpleNamespace(iteration=3),
        emit=AsyncMock(),
        ce=ce,
        ce_goal_id="g1",
    )
    return ctx, ce_mark, checkpoint_mark, ce


class TestParkForClarificationAtomicity:
    async def test_ce_first_then_derived_checkpoint(self) -> None:
        """CE is written first; the checkpoint status is derived from CE."""
        ctx, ce_mark, checkpoint_mark, _ = _park_ctx()

        await ctx.park_for_clarification({"q": "?"}, reason="execute")

        ce_mark.assert_awaited_once()
        checkpoint_mark.assert_awaited_once()
        kwargs = checkpoint_mark.await_args.kwargs
        assert kwargs["status"] == map_ce_to_index_status("awaiting_clarification")
        assert kwargs["iteration"] == 3

    async def test_ce_failure_leaves_checkpoint_untouched_and_raises(self) -> None:
        """6e19: a CE write failure must not park the checkpoint, and must
        propagate so the caller hard-defers instead of interrupting."""
        ctx, _, checkpoint_mark, _ = _park_ctx(ce_mark_side_effect=RuntimeError("CE unavailable"))

        with pytest.raises(RuntimeError, match="CE unavailable"):
            await ctx.park_for_clarification({"q": "?"})

        checkpoint_mark.assert_not_awaited()

    async def test_checkpoint_failure_propagates_with_ce_parked(self) -> None:
        """bf99: a checkpoint write failure surfaces; CE stays parked as the
        source of truth and load-time reconciliation converges the cache."""
        ctx, ce_mark, _, _ = _park_ctx(checkpoint_side_effect=RuntimeError("db unavailable"))

        with pytest.raises(RuntimeError, match="db unavailable"):
            await ctx.park_for_clarification({"q": "?"})

        ce_mark.assert_awaited_once()
