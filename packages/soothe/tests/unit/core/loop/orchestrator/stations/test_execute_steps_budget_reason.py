"""Execute node propagates the tool-budget reason code into completion events.

A step cut short by the per-step tool call budget must surface
`reason="tool_budget_exhausted"` on both the `step_completion_report` event
payload and the `step_completed` payload sent to the TUI, per the
blocked-on-recommendations from the tool-budget diagnostics review.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from soothe.sloop.engine.execute.executor import StepWaveStart
from soothe.sloop.engine.execute.step_wave_types import (
    TOOL_BUDGET_EXHAUSTED,
    StepCompletionReport,
)
from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
from soothe.sloop.state.schemas import AgentDecision, StepAction, StepExecutionRecord
from soothe.sloop.stations.execute.execute import node_execute


async def _fake_execute_stream(*_args: Any, **_kwargs: Any):
    yield StepWaveStart(steps=(StepAction(id="TQJ-01", description="Lookup step"),))
    yield StepCompletionReport(
        step_id="TQJ-01",
        summary="I searched the workspace for matches.",
        iteration=1,
        last_agent_message="Found 3 candidate files.",
        reason=TOOL_BUDGET_EXHAUSTED,
    )
    yield StepExecutionRecord(
        step_id="TQJ-01",
        success=True,
        duration_ms=250,
        thread_id="thread-1",
        tool_call_count=75,
        hit_tool_budget=True,
    )


async def _fake_execute_stream_no_budget(*_args: Any, **_kwargs: Any):
    yield StepWaveStart(steps=(StepAction(id="TQJ-02", description="Plain step"),))
    yield StepCompletionReport(
        step_id="TQJ-02",
        summary="I finished the plain step.",
        iteration=1,
        last_agent_message="All done.",
    )
    yield StepExecutionRecord(
        step_id="TQJ-02",
        success=True,
        duration_ms=100,
        thread_id="thread-1",
        tool_call_count=2,
        hit_tool_budget=False,
    )


async def _run_node_execute(stream: Any) -> list[tuple[str, Any]]:
    emitted: list[tuple[str, Any]] = []

    async def emit(event_type: str, event_data: Any) -> None:
        emitted.append((event_type, event_data))

    decision = AgentDecision(
        type="execute_steps",
        steps=[StepAction(id="TQJ-01", description="Lookup step")],
        execution_mode="parallel",
    )
    loop_state = MagicMock()
    loop_state.dependency_completion_ids.return_value = set()
    loop_state.workspace = None
    loop_state.thread_id = "thread-1"
    loop_state.working_memory = None
    loop_state.add_step_result = MagicMock()

    scratch = MagicMock()
    scratch.decision = decision
    scratch.plan_result = MagicMock()

    strange_loop = MagicMock()
    strange_loop.config.agent.loop.concurrency.max_parallel_steps = 4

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
    )

    import soothe.sloop.stations.execute.execute as mod

    mock_executor = MagicMock()
    mock_executor.execute = stream
    mod.Executor = MagicMock(return_value=mock_executor)

    await node_execute(ctx, {})
    return emitted


@pytest.mark.asyncio
async def test_budget_cut_completion_report_carries_reason() -> None:
    emitted = await _run_node_execute(_fake_execute_stream)

    report_events = [e for e in emitted if e[0] == "step_completion_report"]
    assert len(report_events) == 1
    assert report_events[0][1]["reason"] == TOOL_BUDGET_EXHAUSTED


@pytest.mark.asyncio
async def test_budget_cut_step_completed_carries_reason() -> None:
    emitted = await _run_node_execute(_fake_execute_stream)

    completed_events = [e for e in emitted if e[0] == "step_completed"]
    assert len(completed_events) == 1
    assert completed_events[0][1]["reason"] == TOOL_BUDGET_EXHAUSTED


@pytest.mark.asyncio
async def test_plain_completion_omits_reason_key() -> None:
    emitted = await _run_node_execute(_fake_execute_stream_no_budget)

    report_events = [e for e in emitted if e[0] == "step_completion_report"]
    completed_events = [e for e in emitted if e[0] == "step_completed"]
    assert len(report_events) == 1
    assert len(completed_events) == 1
    assert "reason" not in report_events[0][1]
    assert "reason" not in completed_events[0][1]
