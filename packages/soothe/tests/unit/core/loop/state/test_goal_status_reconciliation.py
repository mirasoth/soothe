"""Tests for goal status reconciliation (RFC-SDK-003 §6).

CE ``GoalNode.status`` is the sole source of truth; checkpoint
``GoalIndexEntry.status`` is a derived read-through cache.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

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
