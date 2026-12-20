"""Regression nails for Postgres cron store close vs in-flight operations."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from soothe_daemon.cron.store_postgres import PostgresCronJobStore


def _store() -> tuple[PostgresCronJobStore, MagicMock]:
    store = PostgresCronJobStore("postgresql://localhost/soothe_test")
    pool = MagicMock()
    store._pool = pool
    return store, pool


@pytest.mark.asyncio
async def test_close_waits_for_in_flight_writer() -> None:
    store, pool = _store()

    async with store._writer_lock:
        closing = asyncio.create_task(store.close())
        await asyncio.sleep(0.05)
        assert not closing.done()
        assert store._pool is pool
        pool.close.assert_not_called()

    await asyncio.wait_for(closing, timeout=1.0)
    assert store._pool is None
    pool.close.assert_called_once()


@pytest.mark.asyncio
async def test_close_waits_for_in_flight_read() -> None:
    store, pool = _store()
    started = threading.Event()
    release = threading.Event()

    def _slow_get(_pool: object, _job_id: str) -> None:
        started.set()
        release.wait(timeout=2.0)
        return None

    store._get_sync = _slow_get  # type: ignore[method-assign]
    read = asyncio.create_task(store.get("job-1"))
    await asyncio.to_thread(started.wait, 1.0)

    closing = asyncio.create_task(store.close())
    await asyncio.sleep(0.05)
    assert not closing.done()
    pool.close.assert_not_called()

    release.set()
    assert await read is None
    await asyncio.wait_for(closing, timeout=1.0)
    pool.close.assert_called_once()


@pytest.mark.asyncio
async def test_operation_after_close_does_not_reopen_a_pool() -> None:
    store, pool = _store()
    open_pool = MagicMock()
    store._open_pool_sync = open_pool  # type: ignore[method-assign]

    await store.close()

    with pytest.raises(RuntimeError, match="closed"):
        await store.get("job-1")
    open_pool.assert_not_called()
    assert store._pool is None
    pool.close.assert_called_once()
