"""Tests for non-blocking goal-completion tail persistence."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from soothe.context import StepPlanManagerAdapter
from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.planning_models import CompletionStrategy
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch, LoopRuntimeContext
from soothe.sloop.state.schemas import LoopState, PlanResult
from soothe.sloop.stations.completion.finalize import node_goal_completion
from soothe.sloop.utils.messages import LoopAIMessage


def _ctx(
    *,
    loop_state: LoopState,
    plan_manager: StepPlanManagerAdapter,
    strange_loop: Mock,
    state_manager: Mock,
    plan_result: PlanResult,
    ce: ContextEngine,
    goal: GoalNode,
) -> LoopRuntimeContext:
    scratch = LoopPhaseScratch(plan_result=plan_result, iteration_perf_start=None)
    return LoopRuntimeContext(
        strange_loop=strange_loop,
        state_manager=state_manager,
        plan_manager=plan_manager,
        checkpoint=Mock(),
        goal_record=Mock(goal_id="g1"),
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=loop_state,
        emit=AsyncMock(),
        scratch=scratch,
        ce=ce,
        ce_goal_id=goal.id,
    )


@pytest.mark.asyncio
async def test_completed_emits_before_finalize_goal_persistence() -> None:
    """``completed`` wire event must not wait on checkpoint finalize."""
    ce = ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )
    loop_state = LoopState(goal="do thing", thread_id="thr-1")
    goal = GoalNode(description="do thing")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.core_agent = Mock()

    strange_loop._fast_llm = None  # Prevent synthesis LLM calls

    finalize_started = asyncio.Event()
    finalize_release = asyncio.Event()

    async def _slow_finalize(*_args: object, **_kwargs: object) -> None:
        finalize_started.set()
        await finalize_release.wait()

    sm = Mock()
    sm.loop_id = "test-loop-id"
    sm.record_iteration = AsyncMock()
    sm.finalize_goal_in_memory = AsyncMock(side_effect=_slow_finalize)
    sm.finalize_goal = AsyncMock()

    # Add ledger content so LEDGER_DIRECT doesn't fall back to synthesis
    ce.ledger.record_message(
        LoopAIMessage(content="done already", thread_id="thr-1", phase="execute_step"),
        phase="execute_step",
    )

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch(
        "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
        AsyncMock(return_value=True),
    ):
        await node_goal_completion(ctx, {})

    completed_idx = next(
        i for i, c in enumerate(ctx.emit.await_args_list) if c.args and c.args[0] == "completed"
    )
    assert completed_idx >= 0
    assert ctx.tail_persistence_task is not None
    assert not ctx.tail_persistence_task.done()
    assert not finalize_started.is_set()

    await asyncio.wait_for(finalize_started.wait(), timeout=1.0)
    finalize_release.set()
    await ctx.tail_persistence_task
    sm.finalize_goal_in_memory.assert_awaited()
    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task


@pytest.mark.asyncio
async def test_terminal_bootstrap_skips_duplicate_record_iteration() -> None:
    """record_iteration → goal_completion must not checkpoint twice."""
    ce = ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )
    loop_state = LoopState(goal="continue task", thread_id="thr-1", iteration=1)
    goal = GoalNode(description="continue task")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    # Add ledger content so LEDGER_DIRECT doesn't fall back to synthesis
    ce.ledger.record_message(
        LoopAIMessage(content="bootstrap answer", thread_id="thr-1", phase="execute"),
        phase="execute",
    )

    plan_result = PlanResult(
        status="done",
        goal_progress="complete",
        require_goal_completion=True,
        terminal_after_execute=True,
    )
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()

    strange_loop._fast_llm = None  # Prevent synthesis LLM calls

    sm = Mock()
    sm.loop_id = "loop-terminal-bootstrap"
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch(
        "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
        AsyncMock(return_value=True),
    ):
        await node_goal_completion(ctx, {"after_record_route": "goal_completion"})

    sm.record_iteration.assert_not_called()
    assert loop_state.iteration == 1
