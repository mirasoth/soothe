"""Goal-boundary cron callback and shutdown drain tests (IG-836)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from soothe_daemon.query.engine import QueryEngine


def _engine(daemon: SimpleNamespace) -> QueryEngine:
    return QueryEngine(daemon)


@pytest.mark.asyncio
async def test_notify_cron_goal_boundary_forwards_to_service() -> None:
    handler = AsyncMock(return_value=None)
    daemon = SimpleNamespace(_cron_service=SimpleNamespace(handle_goal_completion=handler))
    engine = _engine(daemon)

    await engine._notify_cron_goal_boundary("job-1", success=True)

    handler.assert_awaited_once_with("job-1", True)


@pytest.mark.asyncio
async def test_notify_cron_goal_boundary_reports_failure() -> None:
    handler = AsyncMock(return_value=None)
    daemon = SimpleNamespace(_cron_service=SimpleNamespace(handle_goal_completion=handler))
    engine = _engine(daemon)

    await engine._notify_cron_goal_boundary("job-1", success=False)

    handler.assert_awaited_once_with("job-1", False)


@pytest.mark.asyncio
async def test_notify_cron_goal_boundary_swallows_errors() -> None:
    handler = AsyncMock(side_effect=RuntimeError("cron down"))
    daemon = SimpleNamespace(_cron_service=SimpleNamespace(handle_goal_completion=handler))
    engine = _engine(daemon)

    await engine._notify_cron_goal_boundary("job-1", success=True)

    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_notify_cron_goal_boundary_without_cron_service() -> None:
    engine = _engine(SimpleNamespace())

    await engine._notify_cron_goal_boundary("job-1", success=True)


@pytest.mark.asyncio
async def test_drain_seq_persist_tasks_awaits_in_flight_work() -> None:
    engine = _engine(
        SimpleNamespace(_loop_input_dispatcher=SimpleNamespace(_durable_store=lambda: None))
    )
    finished = asyncio.Event()

    async def _slow() -> None:
        await asyncio.sleep(0.02)
        finished.set()

    task = asyncio.create_task(_slow())
    engine._seq_persist_tasks.add(task)

    await engine.drain_seq_persist_tasks()

    assert finished.is_set()
    assert not engine._seq_persist_tasks


@pytest.mark.asyncio
async def test_drain_cancel_tasks_cancels_orchestrator_work() -> None:
    engine = _engine(SimpleNamespace())

    async def _forever() -> None:
        await asyncio.sleep(3600)

    task = asyncio.create_task(_forever(), name="cancel-loop")
    engine._cancel_orchestrator = SimpleNamespace(_active_cancel_tasks={"loop-a": task})
    await asyncio.sleep(0)

    await engine.drain_cancel_tasks()

    assert task.cancelled()
    assert engine._cancel_orchestrator._active_cancel_tasks == {}


@pytest.mark.asyncio
async def test_drain_cancel_tasks_without_orchestrator() -> None:
    engine = _engine(SimpleNamespace())

    await engine.drain_cancel_tasks()
