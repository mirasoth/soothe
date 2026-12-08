"""Unknown-step-id sentinels exit the drain loop instead of hanging."""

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
from soothe.sloop.engine.execute.step_wave_types import _ParallelStepDone
from soothe.sloop.state.schemas import LoopState, StepAction, StepExecutionRecord


def _make_ce() -> ContextEngine:
    """Create a ContextEngine with sqlite :memory: backend for tests."""
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _ok_result(step_id: str) -> _ExecuteStepResult:
    return _ExecuteStepResult(
        step_result=StepExecutionRecord(
            step_id=step_id,
            success=True,
            outcome={"type": "generic"},
            duration_ms=1,
            thread_id="t-drain",
        ),
        messages=[AIMessage(content="ok")],
        output="ok",
    )


@pytest.mark.asyncio
async def test_unknown_sentinel_exits_drain_loop_without_hanging() -> None:
    """A bogus step id consumes the expected completion slot; the loop exits.

    The unknown sentinel arrives while the real step is still running, so the
    drain loop cancels the outstanding task at the detection point and the
    wave unwinds instead of blocking on `live_queue.get()` forever.
    """

    async def fake_collect(
        step: StepAction,
        thread_id: str,
        workspace: str | None = None,
        *,
        live_event_queue: asyncio.Queue[Any] | None = None,
        **kwargs: Any,
    ) -> _ExecuteStepResult:
        del thread_id, workspace, kwargs
        assert live_event_queue is not None
        live_event_queue.put_nowait(_ParallelStepDone("bogus-id", _ExecuteStepResult()))
        # Stay in flight long enough for the consumer to observe the bogus
        # sentinel first; it is cancelled from the unknown-exit guard.
        await asyncio.sleep(0.2)
        return _ok_result(step.id)

    ce = _make_ce()
    state = LoopState(goal="g", thread_id="t-drain", iteration=0, max_iterations=4)
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    state.bind_ce(ce, goal.id)

    executor = Executor(MagicMock(), max_parallel_steps=4, context_engine=ce)
    executor._run_step = fake_collect  # type: ignore[method-assign]
    executor._step_report_card = AsyncMock(return_value=(None, None))  # type: ignore[method-assign]

    steps = [StepAction(id="s1", description="only step")]
    results: list[Any] = []

    async def consume() -> None:
        async for item in executor._run_wave(steps, state):
            results.append(item)

    # The 5 s timeout fails the test instead of hanging on regression.
    await asyncio.wait_for(consume(), timeout=5.0)

    # The wave terminated without hanging; the cancelled step has no record.
    assert not any(isinstance(r, StepExecutionRecord) for r in results)
    # The unprocessed slot still feeds the wave digest as a failed step.
    assert state.prior_progress is not None
    assert state.prior_progress.steps_failed == 1
