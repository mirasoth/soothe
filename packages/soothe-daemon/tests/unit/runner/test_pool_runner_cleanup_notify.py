"""Regression nails for process-pool cleanup notifications and shutdown cancel."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe_daemon.runner.pool_runner import ProcessPool, WorkerProcess, WorkerStatus


def _make_pool(worker: WorkerProcess) -> ProcessPool:
    pool = ProcessPool.__new__(ProcessPool)
    pool._workers = {worker.worker_id: worker}
    pool._workers_by_loop_id = {"loop-abc": worker.worker_id}
    pool._pending_responses = {}
    pool._stream_drop_counts = {}
    return pool


def _worker(*, alive: bool) -> WorkerProcess:
    process = MagicMock()
    process.pid = None
    process.is_alive.side_effect = [alive, False] if alive else [False]
    return WorkerProcess(
        process=process,
        request_queue=MagicMock(),
        response_queue=MagicMock(),
        cancel_event=MagicMock(),
        worker_id="process-worker-0",
        status=WorkerStatus.BUSY,
        current_loop_id="loop-abc",
        current_request_id="req-123",
    )


@pytest.mark.asyncio
async def test_force_kill_already_dead_worker_notifies_waiters() -> None:
    worker = _worker(alive=False)
    pool = _make_pool(worker)
    notify = AsyncMock()
    pool._notify_worker_slot_available = notify

    await pool.force_kill_worker(worker.worker_id)

    notify.assert_awaited_once()
    assert pool._workers == {}


@pytest.mark.asyncio
async def test_force_kill_terminated_worker_notifies_waiters() -> None:
    worker = _worker(alive=True)
    pool = _make_pool(worker)
    notify = AsyncMock()
    pool._notify_worker_slot_available = notify

    await pool.force_kill_worker(worker.worker_id)

    notify.assert_awaited_once()
    assert pool._workers == {}


@pytest.mark.asyncio
async def test_shutdown_sets_cancel_event_for_busy_worker() -> None:
    worker = _worker(alive=False)
    worker.cancel_event = MagicMock()
    worker.cancel_event.is_set.return_value = False
    worker.process.is_alive.side_effect = [True, False, False, False]
    pool = _make_pool(worker)
    pool._running = True
    pool._notify_worker_slot_available = AsyncMock()
    pool._dispatch_stats_task = None
    pool._health_task = None
    pool._bridge_tasks = {}
    pool._abandon_drain_tasks = set()
    pool._worker_available = None

    await pool.shutdown()

    worker.cancel_event.set.assert_called_once()


@pytest.mark.asyncio
async def test_shutdown_delivers_cancelled_terminal_to_pending_consumer() -> None:
    """A consumer blocked on its response queue unblocks when shutdown runs."""
    worker = _worker(alive=False)
    worker.cancel_event = MagicMock()
    worker.cancel_event.is_set.return_value = False
    worker.process.is_alive.side_effect = [True, False, False, False]
    pool = _make_pool(worker)
    response_queue: asyncio.Queue = asyncio.Queue()
    pool._pending_responses = {"req-123": response_queue}
    pool._running = True
    pool._notify_worker_slot_available = AsyncMock()
    pool._dispatch_stats_task = None
    pool._health_task = None
    pool._bridge_tasks = {}
    pool._abandon_drain_tasks = set()
    pool._worker_available = None

    await pool.shutdown()

    assert response_queue.get_nowait() == ("ready", None)
    assert response_queue.get_nowait() == ("cancelled", None)
