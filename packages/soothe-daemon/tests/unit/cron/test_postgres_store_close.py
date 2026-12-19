"""Regression nail for Postgres cron store close vs in-flight writes."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from soothe_daemon.cron.store_postgres import PostgresCronJobStore


@pytest.mark.asyncio
async def test_close_waits_for_in_flight_writer() -> None:
    store = PostgresCronJobStore.__new__(PostgresCronJobStore)
    pool = MagicMock()
    store._pool = pool
    store._init_lock = asyncio.Lock()
    store._writer_lock = asyncio.Lock()

    async with store._writer_lock:
        closing = asyncio.create_task(store.close())
        await asyncio.sleep(0.05)
        assert not closing.done()
        assert store._pool is pool
        pool.close.assert_not_called()

    await asyncio.wait_for(closing, timeout=1.0)
    assert store._pool is None
    pool.close.assert_called_once()
