"""Display caps on `StepCompletionReport` text fields.

The report rides a display-only event into the TUI cognition card; every text
field is clipped at construction (`summary` to `_CONTENT_CAP`,
`last_agent_message` to `_LAST_AGENT_MESSAGE_DISPLAY_CAP`) so the TUI,
events, and summary consumers all receive consistently bounded inputs.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage

from soothe.sloop.engine.execute.executor import Executor
from soothe.sloop.engine.execute.step_completion_report import StepCompletionOutput
from soothe.sloop.engine.execute.step_wave_types import (
    _CONTENT_CAP,
    _LAST_AGENT_MESSAGE_DISPLAY_CAP,
    StepCompletionReport,
)
from soothe.sloop.state.schemas import LoopState, StepAction, StepExecutionRecord


def test_short_last_agent_message_passes_through_uncapped() -> None:
    report = StepCompletionReport(
        step_id="HJU-01",
        summary="I finished the grep.",
        last_agent_message="The grep found 3 matches in binding.py.",
    )
    assert report.last_agent_message == "The grep found 3 matches in binding.py."


def test_empty_last_agent_message_stays_empty() -> None:
    report = StepCompletionReport(step_id="HJU-01", summary="done")
    assert report.last_agent_message == ""


def test_oversized_last_agent_message_is_clipped_to_cap() -> None:
    oversized = "x" * (_LAST_AGENT_MESSAGE_DISPLAY_CAP + 1234)
    report = StepCompletionReport(
        step_id="HJU-01",
        summary="done",
        last_agent_message=oversized,
    )
    assert len(report.last_agent_message) == _LAST_AGENT_MESSAGE_DISPLAY_CAP
    assert report.last_agent_message == oversized[:_LAST_AGENT_MESSAGE_DISPLAY_CAP]


def test_exactly_at_cap_is_not_clipped() -> None:
    at_cap = "y" * _LAST_AGENT_MESSAGE_DISPLAY_CAP
    report = StepCompletionReport(
        step_id="HJU-01",
        summary="done",
        last_agent_message=at_cap,
    )
    assert report.last_agent_message == at_cap


def test_cap_applies_on_replacement_construction() -> None:
    """dataclasses.replace goes through __init__, so the cap still applies."""
    import dataclasses

    base = StepCompletionReport(step_id="HJU-01", summary="done", last_agent_message="short")
    replaced = dataclasses.replace(
        base, last_agent_message="z" * (_LAST_AGENT_MESSAGE_DISPLAY_CAP + 1)
    )
    assert len(replaced.last_agent_message) == _LAST_AGENT_MESSAGE_DISPLAY_CAP


def test_oversized_summary_is_clipped_to_content_cap() -> None:
    oversized = "s" * (_CONTENT_CAP + 77)
    report = StepCompletionReport(
        step_id="HJU-01",
        summary=oversized,
        last_agent_message="done",
    )
    assert len(report.summary) == _CONTENT_CAP
    assert report.summary == oversized[:_CONTENT_CAP]


def test_summary_exactly_at_content_cap_is_not_clipped() -> None:
    at_cap = "t" * _CONTENT_CAP
    report = StepCompletionReport(step_id="HJU-01", summary=at_cap)
    assert report.summary == at_cap


def test_summary_cap_applies_on_replacement_construction() -> None:
    """dataclasses.replace goes through __init__, so the cap still applies."""
    import dataclasses

    base = StepCompletionReport(step_id="HJU-01", summary="done")
    replaced = dataclasses.replace(base, summary="u" * (_CONTENT_CAP + 1))
    assert len(replaced.summary) == _CONTENT_CAP


def _make_executor() -> Executor:
    ce = MagicMock()
    ce.ledger = MagicMock()
    agent = MagicMock()
    agent.execution_astream = MagicMock(return_value=iter(()))
    agent.execution_aget_state = AsyncMock(return_value=MagicMock())
    agent.aget_state = AsyncMock(return_value=MagicMock())
    agent.can_read_graph_state = False
    return Executor(agent, context_engine=ce)


@pytest.mark.asyncio
async def test_step_completion_report_clips_oversized_ai_content() -> None:
    """The executor-built report carries the ledger AI content clipped to the cap."""
    from soothe.sloop.engine.execute.step_wave_types import _ExecuteStepResult

    executor = _make_executor()
    oversized = "w" * (_LAST_AGENT_MESSAGE_DISPLAY_CAP + 500)

    result = _ExecuteStepResult(
        events=[],
        step_result=StepExecutionRecord(
            step_id="step-big",
            success=True,
            duration_ms=100,
            thread_id="thread-1",
            tool_call_count=2,
        ),
        messages=[AIMessage(content=oversized)],
        output=oversized,
        final_assistant_text=oversized,
    )

    state = LoopState(thread_id="thread-1", goal="do work")
    state.iteration = 3
    state.current_decision = None

    with patch.object(
        executor,
        "_summarize_step_report",
        new=AsyncMock(
            return_value=StepCompletionOutput(
                summary="I finished the step.", report="Detailed report."
            )
        ),
    ):
        report, step_report = await executor._step_report_card(
            StepAction(id="step-big", description="run a command", kind="action"),
            result,
            state,
        )

    assert report is not None
    assert report.summary == "I finished the step."
    assert step_report == "Detailed report."
    assert len(report.last_agent_message) == _LAST_AGENT_MESSAGE_DISPLAY_CAP
    assert report.last_agent_message == oversized[:_LAST_AGENT_MESSAGE_DISPLAY_CAP]


@pytest.mark.asyncio
async def test_step_completion_report_clips_oversized_summary() -> None:
    """The executor-built report clips an oversized summary line to the cap."""
    from soothe.sloop.engine.execute.step_wave_types import _ExecuteStepResult

    executor = _make_executor()
    oversized_summary = "s" * (_CONTENT_CAP + 900)

    result = _ExecuteStepResult(
        events=[],
        step_result=StepExecutionRecord(
            step_id="step-big-summary",
            success=True,
            duration_ms=100,
            thread_id="thread-1",
            tool_call_count=2,
        ),
        messages=[AIMessage(content="final assistant text")],
        output="final assistant text",
        final_assistant_text="final assistant text",
    )

    state = LoopState(thread_id="thread-1", goal="do work")
    state.iteration = 3
    state.current_decision = None

    with patch.object(
        executor,
        "_summarize_step_report",
        new=AsyncMock(
            return_value=StepCompletionOutput(summary=oversized_summary, report="Detailed.")
        ),
    ):
        report, _ = await executor._step_report_card(
            StepAction(id="step-big-summary", description="run a command", kind="action"),
            result,
            state,
        )

    assert report is not None
    assert len(report.summary) == _CONTENT_CAP
    assert report.summary == oversized_summary[:_CONTENT_CAP]
    assert report.last_agent_message == "final assistant text"


@pytest.mark.asyncio
async def test_execute_station_emits_bounded_step_completion_report_event() -> None:
    """The station event payload carries the already-bounded report fields."""
    from typing import Any

    from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
    from soothe.sloop.state.schemas import AgentDecision
    from soothe.sloop.stations.execute.execute import node_execute

    oversized_summary = "s" * (_CONTENT_CAP + 123)
    oversized_message = "m" * (_LAST_AGENT_MESSAGE_DISPLAY_CAP + 45)

    async def _fake_execute_stream(*_args: Any, **_kwargs: Any):
        yield StepCompletionReport(
            step_id="RYT-01",
            summary=oversized_summary,
            iteration=2,
            last_agent_message=oversized_message,
        )
        yield StepExecutionRecord(
            step_id="RYT-01",
            success=True,
            duration_ms=100,
            thread_id="thread-1",
            tool_call_count=1,
        )

    emitted: list[tuple[str, Any]] = []

    async def emit(event_type: str, event_data: Any) -> None:
        emitted.append((event_type, event_data))

    decision = AgentDecision(
        type="execute_steps",
        steps=[StepAction(id="RYT-01", description="First")],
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
    mock_executor.execute = _fake_execute_stream
    mod.Executor = MagicMock(return_value=mock_executor)

    await node_execute(ctx, {})

    report_events = [e for e in emitted if e[0] == "step_completion_report"]
    assert len(report_events) == 1
    payload = report_events[0][1]
    assert len(payload["summary"]) == _CONTENT_CAP
    assert payload["summary"] == oversized_summary[:_CONTENT_CAP]
    assert len(payload["last_agent_message"]) == _LAST_AGENT_MESSAGE_DISPLAY_CAP
    assert payload["last_agent_message"] == oversized_message[:_LAST_AGENT_MESSAGE_DISPLAY_CAP]
