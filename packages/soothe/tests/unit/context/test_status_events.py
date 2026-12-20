"""Fine-grained CE status events and instant DAG persistence."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from soothe.context.engine import _CE_STATUS_EVENT_CAP, ContextEngine
from soothe.context.models import GoalNode, StepExecution, StepNode
from soothe.context.store_sqlite import SqliteContextPersistence


def _ce() -> ContextEngine:
    """Create a ContextEngine with in-memory SQLite persistence."""
    p = SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    return ContextEngine(persistence=p)


def _kinds(goal: GoalNode) -> list[str]:
    """Ordered status-event kinds on a goal."""
    return [e.kind for e in goal.status_events]


class TestStatusEventRecording:
    @pytest.mark.asyncio
    async def test_goal_and_step_transitions_append_events(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Instant goal")
        await ce.add_step(goal.id, StepNode(id="s1", description="Step 1"))
        await ce.activate_step(goal.id, "s1")
        await ce.complete_step(goal.id, "s1", StepExecution(duration_ms=5, tool_call_count=7))
        await ce.complete_goal(goal.id)

        current = await ce.get_goal(goal.id)
        assert current is not None
        assert _kinds(current) == [
            "goal_created",
            "step_added",
            "step_activated",
            "step_completed",
            "goal_completed",
        ]
        completed = current.status_events[3]
        assert completed.step_id == "s1"
        assert completed.status == "completed"
        assert completed.detail["tool_call_count"] == 7
        assert completed.created_at

    @pytest.mark.asyncio
    async def test_record_step_progress_derives_status_without_mutation(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Progress goal")
        await ce.add_step(goal.id, StepNode(id="s1", description="Step 1"))
        await ce.activate_step(goal.id, "s1")

        await ce.record_step_progress(
            goal.id, "s1", kind="tool_budget_exhausted", detail={"tool_call_count": 12}
        )
        current = await ce.get_goal(goal.id)
        assert current is not None
        assert current.steps.nodes["s1"].status == "active"
        assert _kinds(current)[-1] == "tool_budget_exhausted"
        assert current.status_events[-1].status == "active"
        assert current.status_events[-1].detail == {"tool_call_count": 12}

    @pytest.mark.asyncio
    async def test_progress_event_for_missing_step_is_noop(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Missing step goal")
        await ce.record_step_progress(goal.id, "ghost", kind="step_retry")
        current = await ce.get_goal(goal.id)
        assert current is not None
        assert _kinds(current) == ["goal_created"]

    @pytest.mark.asyncio
    async def test_status_events_are_bounded(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Bounded goal")
        await ce.add_step(goal.id, StepNode(id="s1", description="Step 1"))
        for i in range(_CE_STATUS_EVENT_CAP + 20):
            await ce.record_step_progress(goal.id, "s1", kind="tick", detail={"i": i})
        current = await ce.get_goal(goal.id)
        assert current is not None
        assert len(current.status_events) == _CE_STATUS_EVENT_CAP
        assert current.status_events[-1].detail == {"i": _CE_STATUS_EVENT_CAP + 19}
        assert current.status_events[0].kind == "tick"


class TestInstantPersistence:
    @pytest.mark.asyncio
    async def test_status_mutation_persists_dag_immediately(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Persist goal")
        await ce.add_step(goal.id, StepNode(id="s1", description="Step 1"))

        loaded = await ce._persistence.load_dag()
        assert loaded is not None
        persisted = loaded.goals[goal.id]
        assert _kinds(persisted) == ["goal_created", "step_added"]
        assert persisted.steps.nodes["s1"].status == "pending"

    @pytest.mark.asyncio
    async def test_snapshot_and_persistence_roundtrip_status_events(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Roundtrip goal")
        await ce.add_step(goal.id, StepNode(id="s1", description="Step 1"))
        await ce.record_step_progress(goal.id, "s1", kind="step_started")
        json.dumps(ce.get_dag_snapshot().model_dump(mode="json"))

        loaded = await ce._persistence.load_dag()
        assert loaded is not None
        assert _kinds(loaded.goals[goal.id]) == ["goal_created", "step_added", "step_started"]

    @pytest.mark.asyncio
    async def test_persistence_failure_marks_dirty_and_converges(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Dirty goal")
        ce._persistence.save_dag = AsyncMock(side_effect=RuntimeError("write failed"))
        await ce.add_step(goal.id, StepNode(id="s1", description="Step 1"))
        assert ce._save_dirty is True

        ce._persistence.save_dag = AsyncMock()
        await ce.save_if_dirty()
        assert ce._save_dirty is False
        ce._persistence.save_dag.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_failed_convergence_stays_dirty(self) -> None:
        """A failed convergence write must not clear the dirty flag."""
        ce = _ce()
        goal = await ce.create_goal("Still dirty goal")
        ce._persistence.save_dag = AsyncMock(side_effect=RuntimeError("write failed"))
        await ce.add_step(goal.id, StepNode(id="s1", description="Step 1"))
        assert ce._save_dirty is True

        # Backend still down at the convergence boundary.
        assert await ce.save_if_dirty() is False
        assert ce._save_dirty is True

        ce._persistence.save_dag = AsyncMock()
        assert await ce.save_if_dirty() is True
        assert ce._save_dirty is False

    @pytest.mark.asyncio
    async def test_add_steps_persists_once_per_batch(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Batch goal")
        ce._persistence.save_dag = AsyncMock()

        await ce.add_steps(
            goal.id,
            [
                StepNode(id="s1", description="Step 1"),
                StepNode(id="s2", description="Step 2"),
                StepNode(id="s3", description="Step 3"),
            ],
        )

        assert ce._persistence.save_dag.await_count == 1

    @pytest.mark.asyncio
    async def test_save_if_dirty_noop_when_clean(self) -> None:
        ce = _ce()
        await ce.create_goal("Clean goal")
        ce._persistence.save_dag = AsyncMock()
        await ce.save_if_dirty()
        ce._persistence.save_dag.assert_not_awaited()


class TestUncoveredStatusMutationPaths:
    """CE status flips outside `_record_status_event` still converge."""

    @pytest.mark.asyncio
    async def test_claim_goal_event_converges_at_save_boundary(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Claim goal")
        claimed = ce.claim_goal(goal.id, loop_id="loop-1")
        assert claimed is not None
        assert claimed.status == "active"
        assert _kinds(claimed) == ["goal_created", "goal_claimed"]
        assert claimed.status_events[-1].detail == {"loop_id": "loop-1"}
        assert ce._save_dirty is True

        await ce.save_if_dirty()
        loaded = await ce._persistence.load_dag()
        assert loaded is not None
        persisted = loaded.goals[goal.id]
        assert persisted.status == "active"
        assert persisted.assigned_loop_id == "loop-1"
        assert _kinds(persisted) == ["goal_created", "goal_claimed"]

    @pytest.mark.asyncio
    async def test_recover_events_persist_immediately(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Recover goal")
        await ce.activate_goal(goal.id, loop_id="loop-1")
        assert await ce.recover() == [goal.id]

        current = await ce.get_goal(goal.id)
        assert current is not None
        assert current.status == "pending"
        assert _kinds(current)[-1] == "goal_recovered"
        assert current.status_events[-1].status == "pending"
        assert current.status_events[-1].detail == {"attempts_after_crash": 1}
        loaded = await ce._persistence.load_dag()
        assert loaded is not None
        assert _kinds(loaded.goals[goal.id]) == _kinds(current)

    @pytest.mark.asyncio
    async def test_recover_budget_exhaustion_emits_both_events(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Exhausted goal")
        goal.max_retries = 0
        await ce.activate_goal(goal.id)
        assert await ce.recover() == []
        current = await ce.get_goal(goal.id)
        assert current is not None
        assert current.status == "failed"
        assert _kinds(current)[-2:] == ["goal_recovered", "goal_failed"]
        loaded = await ce._persistence.load_dag()
        assert loaded is not None
        assert _kinds(loaded.goals[goal.id]) == _kinds(current)

    @pytest.mark.asyncio
    async def test_direct_step_status_event_persists_immediately(self) -> None:
        ce = _ce()
        goal = await ce.create_goal("Direct mutation goal")
        await ce.add_step(goal.id, StepNode(id="s1", description="Step 1"))
        goal.steps.mark_decomposed("s1")
        await ce.record_status_event(
            goal.id, kind="step_decomposed", status="decomposed", step_id="s1"
        )
        await ce.fail_step(goal.id, "s1", StepExecution(error="retry me"))
        goal.steps.reset_failed_step("s1")
        await ce.record_status_event(goal.id, kind="step_reset", status="pending", step_id="s1")

        loaded = await ce._persistence.load_dag()
        assert loaded is not None
        persisted = loaded.goals[goal.id]
        assert persisted.steps.nodes["s1"].status == "pending"
        assert persisted.steps.nodes["s1"].prior_execution is not None
        assert _kinds(persisted)[-2:] == ["step_failed", "step_reset"]
        assert persisted.status_events[-1].step_id == "s1"
