"""Cancel/interrupt mid-wave keeps ledger evidence for gathered siblings.

Per-step ledger writes happen as each sentinel is processed, so a wave that
unwinds on CancelledError/GraphInterrupt must still carry the pairs of the
steps that already finished, plus the finalize snapshot and wave metrics.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor, _ExecuteStepResult
from soothe.sloop.state.schemas import LoopState, StepAction, StepExecutionRecord


def _make_ce() -> ContextEngine:
    """Create a ContextEngine with sqlite :memory: backend for tests."""
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _bound_state(ce: ContextEngine) -> LoopState:
    state = LoopState(goal="g", thread_id="t-cancel", iteration=0, max_iterations=4)
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    state.bind_ce(ce, goal.id)
    return state


def _ok_result(step_id: str) -> _ExecuteStepResult:
    return _ExecuteStepResult(
        step_result=StepExecutionRecord(
            step_id=step_id,
            success=True,
            outcome={"type": "generic"},
            duration_ms=5,
            thread_id="t-cancel",
            tool_call_count=2,
        ),
        messages=[AIMessage(content="done")],
        output="done",
        final_assistant_text="done",
    )


async def _run_wave_with_terminal(
    exc: BaseException,
) -> tuple[ContextEngine, LoopState]:
    """Run a two-step wave whose slow step terminates with `exc`."""

    async def fake_collect(
        step: StepAction,
        thread_id: str,
        workspace: str | None = None,
        *,
        live_event_queue: asyncio.Queue[Any] | None = None,
        **kwargs: Any,
    ) -> _ExecuteStepResult:
        del thread_id, workspace, kwargs
        if step.id == "slow":
            await asyncio.sleep(0.15)
            raise exc
        await asyncio.sleep(0.01)
        return _ok_result("fast")

    ce = _make_ce()
    state = _bound_state(ce)
    executor = Executor(MagicMock(), max_parallel_steps=4, context_engine=ce)
    executor._run_step = fake_collect  # type: ignore[method-assign]
    executor._step_report_card = AsyncMock(return_value=(None, None))  # type: ignore[method-assign]

    steps = [
        StepAction(id="fast", description="fast sibling"),
        StepAction(id="slow", description="terminating step"),
    ]
    with pytest.raises(type(exc)):
        async for _ in executor._run_wave(steps, state):
            pass
    return ce, state


@pytest.mark.asyncio
async def test_cancel_mid_wave_keeps_sibling_ledger_pair_and_finalize() -> None:
    ce, state = await _run_wave_with_terminal(asyncio.CancelledError())

    msgs = ce.ledger.get_messages()
    step_ids = [getattr(m, "step_id", None) for m in msgs]
    assert step_ids == ["fast", "fast"]
    assert msgs[1].content == "done"
    # Finalize snapshot and wave metrics were recorded for the gathered subset.
    assert state.last_execute_wave_parallel_multi_step is True
    assert state.last_wave_tool_call_count == 2


@pytest.mark.asyncio
async def test_graph_interrupt_mid_wave_keeps_sibling_ledger_pair() -> None:
    from langgraph.errors import GraphInterrupt

    ce, state = await _run_wave_with_terminal(GraphInterrupt(("pause",)))

    msgs = ce.ledger.get_messages()
    step_ids = [getattr(m, "step_id", None) for m in msgs]
    assert step_ids == ["fast", "fast"]
    assert state.last_execute_wave_parallel_multi_step is True
    assert state.last_wave_tool_call_count == 2
