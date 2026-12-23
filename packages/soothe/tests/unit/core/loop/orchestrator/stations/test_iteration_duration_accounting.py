"""Iteration timer accounting: stamp at execute entry, consume at record.

`LoopPhaseScratch.iteration_perf_start` was declared but never stamped, so
`total_duration_ms` accumulated only sub-millisecond tails and goal
completion reported `duration=3ms` for multi-minute goals.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch, LoopRuntimeContext
from soothe.sloop.relay.relay import LoopRelay
from soothe.sloop.state.schemas import AgentDecision, LoopState, StepAction, StepExecutionRecord
from soothe.sloop.stations.execute.execute import node_execute
from soothe.sloop.stations.execute.record_progress import node_record_iteration


def _make_record(step_id: str) -> StepExecutionRecord:
    return StepExecutionRecord(
        step_id=step_id,
        success=True,
        output="done",
        error=None,
        error_type=None,
        duration_ms=100,
        tool_call_count=1,
        thread_id="thread-1",
    )


async def _run_execute_wave(monkeypatch: pytest.MonkeyPatch, records: list[StepExecutionRecord]):
    """Drive node_execute through a stubbed Executor wave; return the ctx."""

    async def emit(event_type: str, event_data: Any) -> None:
        pass

    loop_state = LoopState(
        goal="test goal",
        thread_id="thread-1",
        workspace=None,
        iteration=0,
        max_iterations=10,
    )
    scratch = LoopPhaseScratch()
    scratch.decision = AgentDecision(
        type="execute_steps",
        steps=[StepAction(id="A-01", description="work")],
        execution_mode="parallel",
    )
    scratch.plan_result = MagicMock()

    strange_loop = MagicMock()
    strange_loop.config.agent.loop.concurrency.max_parallel_steps = 4
    strange_loop.core_agent.graph.checkpointer = None

    ctx = LoopRuntimeContext(
        strange_loop=strange_loop,
        state_manager=MagicMock(loop_id="loop-1"),
        plan_manager=MagicMock(),
        checkpoint=MagicMock(),
        goal_record=None,
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=loop_state,
        emit=emit,
        scratch=scratch,
        clarification_policy=object(),
        relay=LoopRelay(loop_id="loop-1", emit=emit),
    )

    async def _stub_execute(*_a: Any, **_k: Any):
        for record in records:
            yield record

    mock_executor = MagicMock()
    mock_executor.execute = _stub_execute

    import soothe.sloop.stations.execute.execute as mod

    monkeypatch.setattr(mod, "Executor", MagicMock(return_value=mock_executor))
    return ctx, await node_execute(ctx, {})


async def test_node_execute_stamps_timer_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = await _run_execute_wave(monkeypatch, [_make_record("A-01")])
    assert ctx.scratch.iteration_perf_start is not None
    assert ctx.scratch.iteration_perf_start <= time.perf_counter()


async def test_node_execute_does_not_restamp_on_reentry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, _ = await _run_execute_wave(monkeypatch, [_make_record("A-01")])
    first = ctx.scratch.iteration_perf_start
    await node_execute(ctx, {})
    assert ctx.scratch.iteration_perf_start == first


async def test_record_iteration_consumes_and_clears_timer() -> None:
    state = LoopState(
        goal="test goal",
        thread_id="thread-1",
        workspace=None,
        iteration=0,
        max_iterations=10,
    )
    scratch = LoopPhaseScratch()
    scratch.iteration_perf_start = time.perf_counter() - 1.5
    decision = MagicMock()
    decision.get_ready_steps = lambda _ids: []
    scratch.decision = decision
    scratch.plan_result = SimpleNamespace(
        status="continue",
        goal_progress="ok",
        next_action="",
        steps=[],
        decision=None,
        terminal_after_execute=False,
    )

    ctx = MagicMock()
    ctx.loop_state = state
    ctx.scratch = scratch
    ctx.goal_record = None
    ctx.state_manager = MagicMock()
    ctx.state_manager.record_iteration = AsyncMock()
    ctx.plan_manager = MagicMock()
    ctx.ce = None
    ctx.ce_goal_id = None
    ctx.rail_interpreter = None
    ctx.emit = AsyncMock()

    result = await node_record_iteration(ctx, {})

    assert state.total_duration_ms >= 1000
    assert scratch.iteration_perf_start is None
    assert result["last_outcome"] == "continue"
