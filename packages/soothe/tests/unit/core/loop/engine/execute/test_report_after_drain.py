"""Step-completion reports yield after the live-event drain (IG-831 P11).

The drain loop yields each step's `StepExecutionRecord` as soon as its
sentinel arrives; the fast-model report calls are awaited only after the
drain completes, so sibling live events never stall on a report deadline.
Ledger rows are recorded first with `step_report=None`, then the report is
backfilled onto the row.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor, _ExecuteStepResult
from soothe.sloop.engine.execute.step_wave_types import StepCompletionReport
from soothe.sloop.state.schemas import LoopState, StepAction, StepExecutionRecord


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _bound_state(ce: ContextEngine) -> LoopState:
    state = LoopState(goal="g", thread_id="t-drain", iteration=0, max_iterations=4)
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
            thread_id="t-drain",
            tool_call_count=1,
        ),
        messages=[AIMessage(content=f"done {step_id}")],
        output=f"done {step_id}",
        final_assistant_text=f"done {step_id}",
    )


def _steps() -> list[StepAction]:
    return [
        StepAction(id="s1", description="first step"),
        StepAction(id="s2", description="second step"),
    ]


@pytest.mark.asyncio
async def test_reports_yield_after_all_step_records() -> None:
    """Every StepExecutionRecord precedes every StepCompletionReport."""
    ce = _make_ce()
    state = _bound_state(ce)
    executor = Executor(MagicMock(), max_parallel_steps=4, context_engine=ce)

    async def fake_collect(
        step: StepAction,
        thread_id: str,
        workspace: str | None = None,
        *,
        live_event_queue: asyncio.Queue[Any] | None = None,
        **kwargs: Any,
    ) -> _ExecuteStepResult:
        del thread_id, workspace, kwargs
        if live_event_queue is not None:
            await asyncio.sleep(0.01 if step.id == "s1" else 0.05)
        return _ok_result(step.id)

    async def fake_report(
        step: StepAction, result: _ExecuteStepResult, state: LoopState
    ) -> tuple[StepCompletionReport | None, str | None]:
        del result, state
        await asyncio.sleep(0.05)
        return (
            StepCompletionReport(step_id=step.id, summary=f"summary {step.id}", iteration=0),
            f"report {step.id}",
        )

    executor._run_step = fake_collect  # type: ignore[method-assign]
    executor._step_report_card = fake_report  # type: ignore[method-assign]

    order: list[tuple[str, str]] = []
    async for item in executor._run_wave(_steps(), state):
        if isinstance(item, StepExecutionRecord):
            order.append(("record", item.step_id))
        elif isinstance(item, StepCompletionReport):
            order.append(("report", item.step_id))

    assert [k for k, _ in order] == ["record", "record", "report", "report"]
    first_report_idx = next(i for i, (k, _) in enumerate(order) if k == "report")
    record_idxs = [i for i, (k, _) in enumerate(order) if k == "record"]
    assert all(i < first_report_idx for i in record_idxs)

    # Backfill landed: both ledger AI rows carry their detailed report.
    ai_rows = [m for m in ce.ledger.get_messages() if type(m).__name__ == "LoopAIMessage"]
    reports = {getattr(m, "step_id", None): getattr(m, "step_report", None) for m in ai_rows}
    assert reports == {"s1": "report s1", "s2": "report s2"}


@pytest.mark.asyncio
async def test_cancelled_wave_cancels_report_tasks_without_hanging() -> None:
    """A cancel unwinding the drain cancels pending report tasks promptly."""
    ce = _make_ce()
    state = _bound_state(ce)
    executor = Executor(MagicMock(), max_parallel_steps=4, context_engine=ce)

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
            await asyncio.sleep(0.1)
            raise asyncio.CancelledError()
        await asyncio.sleep(0.01)
        return _ok_result("fast")

    report_tasks: list[asyncio.Task[Any]] = []

    async def slow_report(
        step: StepAction, result: _ExecuteStepResult, state: LoopState
    ) -> tuple[None, None]:
        report_tasks.append(asyncio.current_task())
        await asyncio.sleep(30)
        return (None, None)  # pragma: no cover

    executor._run_step = fake_collect  # type: ignore[method-assign]
    executor._step_report_card = slow_report  # type: ignore[method-assign]

    start = time.perf_counter()
    with pytest.raises(asyncio.CancelledError):
        async for _ in executor._run_wave(
            [
                StepAction(id="fast", description="fast sibling"),
                StepAction(id="slow", description="cancelling step"),
            ],
            state,
        ):
            pass
    elapsed = time.perf_counter() - start

    assert elapsed < 5
    assert report_tasks, "the fast step must have scheduled a report task"
    await asyncio.sleep(0)
    assert all(t.cancelled() or t.done() for t in report_tasks)


@pytest.mark.asyncio
async def test_failing_report_is_skipped_not_fatal() -> None:
    """A report task that raises is logged and skipped; the wave still completes."""

    ce = _make_ce()
    state = _bound_state(ce)
    executor = Executor(MagicMock(), max_parallel_steps=2, context_engine=ce)

    async def fake_collect(
        step: StepAction,
        thread_id: str,
        workspace: str | None = None,
        *,
        live_event_queue: asyncio.Queue[Any] | None = None,
        **kwargs: Any,
    ) -> _ExecuteStepResult:
        del thread_id, workspace, kwargs
        return _ok_result(step.id)

    async def failing_report(
        step: StepAction, result: _ExecuteStepResult, state: LoopState
    ) -> tuple[StepCompletionReport | None, str | None]:
        del result, state
        raise RuntimeError("fast model down")

    executor._run_step = fake_collect  # type: ignore[method-assign]
    executor._step_report_card = failing_report  # type: ignore[method-assign]

    results: list[Any] = []
    async for item in executor._run_wave(_steps(), state):
        results.append(item)

    records = [r for r in results if isinstance(r, StepExecutionRecord)]
    assert [r.step_id for r in records] == ["s1", "s2"]
    assert not any(isinstance(r, StepCompletionReport) for r in results)
