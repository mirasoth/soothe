"""Pause-segment snapshot persistence for clarification-paused steps (IG-843).

Regression for loop 9ed4: a step that paused on `ask_user` after 263 tools
closed its resume segment with only the answer echo, and the close assessment
never saw the paused segment's work. The station now persists each paused
segment as a `StepNode.pause_executions` snapshot; the resumed dispatch's
close assessment merges them (see `test_step_close_report.py` for the merge).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode, StepExecution, StepNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.step_wave_types import StepClarificationPause
from soothe.sloop.state.schemas import StepExecutionRecord
from soothe.sloop.stations.execute.execute import (
    _MAX_PAUSE_EXECUTIONS,
    _collect_pause_executions,
    _pause_snapshot_execution,
    _persist_pause_snapshot,
)


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _make_record(step_id: str, *, tool_calls: int = 5) -> StepExecutionRecord:
    return StepExecutionRecord(
        step_id=step_id,
        success=True,
        output="",
        duration_ms=1000,
        tool_call_count=tool_calls,
        thread_id="thread-1",
        outcome={
            "tool_name": "edit_file",
            "tools_completed": tool_calls,
            "output_summary": {"first": "edited engine.py", "last": ""},
            "step_input": "HUMAN ENVELOPE (heavy, dropped from snapshot)",
            "prior_ai_output": "prior ai tail (heavy, dropped from snapshot)",
        },
    )


def _make_ctx(ce: ContextEngine, goal_id: str) -> Any:
    return SimpleNamespace(ce=ce, ce_goal_id=goal_id)


@pytest.mark.asyncio
async def test_persist_pause_snapshot_appends_to_node() -> None:
    """The paused segment's execution lands on the StepNode, slimmed."""
    ce = _make_ce()
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    await ce.add_steps(goal.id, [StepNode(id="A-01", description="work")])
    ctx = _make_ctx(ce, goal.id)

    await _persist_pause_snapshot(
        ctx,
        StepClarificationPause(step_id="A-01", paused_result=_make_record("A-01", tool_calls=26)),
    )

    persisted = await ce.get_goal(goal.id)
    node = persisted.steps.nodes["A-01"]
    assert len(node.pause_executions) == 1
    snapshot = node.pause_executions[0]
    assert snapshot.tool_call_count == 26
    assert snapshot.duration_ms == 1000
    # Heavy keys stay in the ledger; the snapshot keeps the compact summary.
    assert "step_input" not in (snapshot.outcome or {})
    assert "prior_ai_output" not in (snapshot.outcome or {})
    assert snapshot.outcome["output_summary"]["first"] == "edited engine.py"


@pytest.mark.asyncio
async def test_persist_pause_snapshot_bounds_ring() -> None:
    """Repeated pauses append but the per-step ring stays bounded."""
    ce = _make_ce()
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    await ce.add_steps(goal.id, [StepNode(id="A-01", description="work")])
    ctx = _make_ctx(ce, goal.id)

    for i in range(_MAX_PAUSE_EXECUTIONS + 3):
        await _persist_pause_snapshot(
            ctx,
            StepClarificationPause(
                step_id="A-01", paused_result=_make_record("A-01", tool_calls=i + 1)
            ),
        )

    node = (await ce.get_goal(goal.id)).steps.nodes["A-01"]
    assert len(node.pause_executions) == _MAX_PAUSE_EXECUTIONS
    # Oldest entries were dropped; the newest snapshot is last.
    assert node.pause_executions[-1].tool_call_count == _MAX_PAUSE_EXECUTIONS + 3


@pytest.mark.asyncio
async def test_persist_pause_snapshot_without_result_noop() -> None:
    """A pause event without a paused record (legacy shape) persists nothing."""
    ce = _make_ce()
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    await ce.add_steps(goal.id, [StepNode(id="A-01", description="work")])
    ctx = _make_ctx(ce, goal.id)

    await _persist_pause_snapshot(ctx, StepClarificationPause(step_id="A-01"))

    node = (await ce.get_goal(goal.id)).steps.nodes["A-01"]
    assert node.pause_executions == []


@pytest.mark.asyncio
async def test_persist_pause_snapshot_failure_is_non_fatal() -> None:
    """A broken CE must not break the pause flow."""

    class _Boom:
        async def get_goal(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("CE read failed")

        def defer_save(self) -> None:
            return None

    ctx = _make_ctx(_Boom(), "g1")
    await _persist_pause_snapshot(
        ctx, StepClarificationPause(step_id="A-01", paused_result=_make_record("A-01"))
    )


def test_pause_snapshot_execution_maps_record_fields() -> None:
    record = _make_record("A-02", tool_calls=7)
    snapshot = _pause_snapshot_execution(record)
    assert isinstance(snapshot, StepExecution)
    assert snapshot.thread_id == "thread-1"
    assert snapshot.tool_call_count == 7
    assert snapshot.outcome["tool_name"] == "edit_file"


@pytest.mark.asyncio
async def test_collect_pause_executions_snapshots_only_paused_steps() -> None:
    """Collection returns per-step copies for nodes that actually paused."""
    ce = _make_ce()
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    await ce.add_steps(
        goal.id,
        [
            StepNode(id="A-01", description="paused"),
            StepNode(id="A-02", description="clean"),
        ],
    )
    ctx = _make_ctx(ce, goal.id)
    await _persist_pause_snapshot(
        ctx, StepClarificationPause(step_id="A-01", paused_result=_make_record("A-01"))
    )

    collected = await _collect_pause_executions(ctx)
    assert set(collected) == {"A-01"}
    assert len(collected["A-01"]) == 1

    # The collected list is a copy — mutating it leaves the DAG untouched.
    collected["A-01"].append(_pause_snapshot_execution(_make_record("A-01")))
    node = (await ce.get_goal(goal.id)).steps.nodes["A-01"]
    assert len(node.pause_executions) == 1


@pytest.mark.asyncio
async def test_collect_pause_executions_without_ce_empty() -> None:
    ctx = _make_ctx(None, None)
    assert await _collect_pause_executions(ctx) == {}
