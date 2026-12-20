"""Tests for per-loop broadcast budget (Phase 2.2)."""

from __future__ import annotations

import asyncio

import pytest

from soothe_daemon.runtime.loop_broadcast_budget import LoopBroadcastBudget


@pytest.mark.asyncio
async def test_budget_limits_in_flight_per_loop() -> None:
    budget = LoopBroadcastBudget(max_in_flight_per_loop=1)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with budget.slot("loop-a"):
            entered.set()
            await release.wait()

    holder_task = asyncio.create_task(holder())
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    acquired = asyncio.Event()

    async def waiter() -> None:
        async with budget.slot("loop-a"):
            acquired.set()

    waiter_task = asyncio.create_task(waiter())
    await asyncio.sleep(0.05)
    assert not acquired.is_set()

    release.set()
    await asyncio.wait_for(acquired.wait(), timeout=1.0)
    await holder_task
    await waiter_task


@pytest.mark.asyncio
async def test_budget_isolates_loops() -> None:
    budget = LoopBroadcastBudget(max_in_flight_per_loop=1)

    async with budget.slot("loop-a"):
        async with budget.slot("loop-b"):
            pass


@pytest.mark.asyncio
async def test_drop_loop_waits_for_the_creation_guard() -> None:
    budget = LoopBroadcastBudget(max_in_flight_per_loop=1)
    reserved = await budget._reserve("loop-a")
    assert reserved is not None
    key, slot = reserved
    await budget._release(key, slot)

    async with budget._guard:
        drop = asyncio.create_task(budget.drop_loop("loop-a"))
        await asyncio.sleep(0.05)
        assert not drop.done()

    await asyncio.wait_for(drop, timeout=1.0)
    assert budget._slots == {}


@pytest.mark.asyncio
async def test_drop_loop_keeps_the_live_semaphore_for_holders() -> None:
    """A broadcast holding a slot is not joined by a second one after a drop."""
    budget = LoopBroadcastBudget(max_in_flight_per_loop=1)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with budget.slot("loop-a"):
            entered.set()
            await release.wait()

    holder_task = asyncio.create_task(holder())
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    await budget.drop_loop("loop-a")

    acquired = asyncio.Event()

    async def waiter() -> None:
        async with budget.slot("loop-a"):
            acquired.set()

    waiter_task = asyncio.create_task(waiter())
    await asyncio.sleep(0.05)
    assert not acquired.is_set()

    release.set()
    await asyncio.wait_for(acquired.wait(), timeout=1.0)
    await holder_task
    await waiter_task


@pytest.mark.asyncio
async def test_retired_slot_is_evicted_after_the_last_release() -> None:
    budget = LoopBroadcastBudget(max_in_flight_per_loop=1)

    async with budget.slot("loop-a"):
        await budget.drop_loop("loop-a")
        assert "loop-a" in budget._slots

    assert budget._slots == {}
