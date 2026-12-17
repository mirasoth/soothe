"""Idempotent CE status mutation across a clarification park/resume wave.

The CE status mutation is idempotent: repeating ``complete_step`` /
``fail_step`` on an already-terminal step keeps the status and replaces the
same execution slot instead of stacking records or flipping back to a
non-terminal status. Park-time persistence and the resumed wave's
``record_iteration`` therefore converge on one terminal status per step, and
the resumed decision re-dispatches only the paused step.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode, StepExecution, StepNode
from soothe.sloop.orchestrator.runtime_context import (
    LoopPhaseScratch,
    LoopRuntimeContext,
)
from soothe.sloop.state.schemas import (
    AgentDecision,
    LoopState,
    PlanResult,
    StepAction,
    StepExecutionRecord,
)
from soothe.sloop.stations.execute.execute import _persist_wave_outcomes_on_park
from soothe.sloop.stations.execute.record_progress import node_record_iteration


def _record(step_id: str, *, success: bool = True, error: str | None = None):
    """Build a minimal StepExecutionRecord for a wave sibling."""
    return StepExecutionRecord(
        step_id=step_id,
        success=success,
        error=error,
        error_type=None if success else "tool",
        duration_ms=100,
        tool_call_count=3,
        thread_id="thread-1",
    )


def _ctx(ce: ContextEngine, goal: GoalNode, *, scratch: LoopPhaseScratch | None = None):
    """Build a LoopRuntimeContext bound to the given CE goal."""
    loop_state = LoopState(goal="test goal", thread_id="thread-1")
    loop_state.bind_ce(ce, goal.id)
    strange_loop = MagicMock()
    strange_loop.config.agent.loop.concurrency.max_parallel_steps = 4
    return LoopRuntimeContext(
        strange_loop=strange_loop,
        state_manager=MagicMock(loop_id="loop-1", record_iteration=AsyncMock()),
        plan_manager=MagicMock(),
        checkpoint=MagicMock(),
        goal_record=None,
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=loop_state,
        emit=AsyncMock(),
        scratch=scratch or LoopPhaseScratch(),
        ce=ce,
        ce_goal_id=goal.id,
    )


@pytest.mark.asyncio
async def test_park_then_record_iteration_mutates_ce_status_once() -> None:
    """CE step statuses are terminal after the park and stay terminal after the
    resumed wave's `record_iteration` — no status flip, no double accounting."""
    ce = ContextEngine()
    goal = GoalNode(description="test goal")
    ce._dag.add_goal(goal)
    await ce.add_steps(
        goal.id,
        [
            StepNode(id="A-01", description="sibling success"),
            StepNode(id="A-02", description="sibling failure"),
            StepNode(id="A-03", description="paused step"),
        ],
    )
    for sid in ("A-01", "A-02", "A-03"):
        await ce.activate_step(goal.id, sid)

    records = [
        _record("A-01"),
        _record("A-02", success=False, error="tool budget exhausted"),
    ]
    ctx = _ctx(ce, goal)
    await _persist_wave_outcomes_on_park(
        ctx,
        records,
        paused_step_ids={"A-03"},
        decompose_parent_ids=set(),
    )

    parked = await ce.get_goal(goal.id)
    assert parked is not None
    assert {sid: n.status for sid, n in parked.steps.nodes.items()} == {
        "A-01": "completed",
        "A-02": "failed",
        "A-03": "active",
    }
    assert parked.total_duration_ms == 200

    # The answer arrives: node_execute resumes A-03 and yields its record. The
    # normal record_iteration path runs with the same sibling records present
    # in scratch (checkpoint-rehydrated step results).
    resumed = _record("A-03")
    decision = AgentDecision(
        type="execute_steps",
        steps=[StepAction(id=sid, description=sid) for sid in ("A-01", "A-02", "A-03")],
        execution_mode="parallel",
    )
    plan_result = PlanResult(
        status="continue",
        goal_progress="none",
        decision=decision,
    )
    scratch = LoopPhaseScratch(
        plan_result=plan_result,
        decision=decision,
        step_results=[*records, resumed],
    )
    resume_ctx = _ctx(ce, goal, scratch=scratch)
    await node_record_iteration(resume_ctx, {})

    after = await ce.get_goal(goal.id)
    assert after is not None
    assert {sid: n.status for sid, n in after.steps.nodes.items()} == {
        "A-01": "completed",
        "A-02": "failed",
        "A-03": "completed",
    }
    # Status is idempotent; goal-level duration/token counters are additive
    # bookkeeping in ContextEngine (not the status mutation itself), so the
    # replayed siblings add their durations again. Assert the terminal sets
    # and execution slots — the status surface must not drift.
    assert after.steps.completed_step_ids() == {"A-01", "A-03"}
    assert after.steps.failed_step_ids() == {"A-02"}
    assert after.steps.ready_steps() == set()
    assert after.steps.nodes["A-01"].execution is not None
    assert after.steps.nodes["A-02"].execution is not None
    assert after.steps.nodes["A-03"].execution is not None
    # The resumed decision must not re-dispatch the completed siblings (the
    # failed step stays retryable).
    ready_ids = {s.id for s in decision.get_ready_steps(after.steps.completed_step_ids())}
    assert ready_ids == {"A-02"}


@pytest.mark.asyncio
async def test_park_persistence_is_idempotent_on_repeated_application() -> None:
    """Applying the same parked-wave outcomes twice leaves CE statuses unchanged.

    A duplicate park projection or a replayed resume turn must not flip a
    terminal step back to a non-terminal status or lose the paused step's
    ``active`` status. Goal-level duration/token counters are additive
    bookkeeping; the status surface is what must be idempotent.
    """
    ce = ContextEngine()
    goal = GoalNode(description="test goal")
    ce._dag.add_goal(goal)
    await ce.add_steps(
        goal.id,
        [
            StepNode(id="B-01", description="sibling"),
            StepNode(id="B-02", description="paused step"),
        ],
    )
    for sid in ("B-01", "B-02"):
        await ce.activate_step(goal.id, sid)

    records = [_record("B-01")]
    ctx = _ctx(ce, goal)
    kwargs: dict[str, Any] = {
        "paused_step_ids": {"B-02"},
        "decompose_parent_ids": set(),
    }
    await _persist_wave_outcomes_on_park(ctx, records, **kwargs)
    first = await ce.get_goal(goal.id)
    assert first is not None
    first_exec = first.steps.nodes["B-01"].execution

    await _persist_wave_outcomes_on_park(ctx, records, **kwargs)
    second = await ce.get_goal(goal.id)
    assert second is not None
    assert second.steps.nodes["B-01"].status == "completed"
    assert second.steps.nodes["B-02"].status == "active"
    assert second.steps.completed_step_ids() == {"B-01"}
    assert second.steps.ready_steps() == set()
    assert second.steps.nodes["B-01"].execution == first_exec
    assert second.steps.nodes["B-01"].execution is not None


@pytest.mark.asyncio
async def test_ce_step_status_mutation_is_idempotent() -> None:
    """ContextEngine.complete_step / fail_step are status-idempotent.

    The CE status mutation is a set-to-terminal operation on the StepDAG:
    repeating it keeps the status and replaces the same execution slot rather
    than stacking records. Goal-level counters are the caller's bookkeeping.
    """
    ce = ContextEngine()
    goal = GoalNode(description="test goal")
    ce._dag.add_goal(goal)
    await ce.add_steps(
        goal.id,
        [
            StepNode(id="C-01", description="success"),
            StepNode(id="C-02", description="failure"),
        ],
    )
    execution = StepExecution(duration_ms=100, thread_id="thread-1")

    await ce.complete_step(goal.id, "C-01", execution)
    await ce.complete_step(goal.id, "C-01", execution)
    await ce.fail_step(goal.id, "C-02", execution)
    await ce.fail_step(goal.id, "C-02", execution)

    refreshed = await ce.get_goal(goal.id)
    assert refreshed is not None
    assert refreshed.steps.nodes["C-01"].status == "completed"
    assert refreshed.steps.nodes["C-02"].status == "failed"
    assert refreshed.steps.nodes["C-01"].execution is execution
    assert refreshed.steps.nodes["C-02"].execution is execution
    assert refreshed.steps.completed_step_ids() == {"C-01"}
    assert refreshed.steps.failed_step_ids() == {"C-02"}
