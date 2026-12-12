"""Unit tests for the tracked background-task registry (IG-836)."""

from __future__ import annotations

import asyncio

import pytest

from soothe_daemon.runtime.tracked_tasks import TrackedTaskRegistry


@pytest.mark.asyncio
async def test_spawn_tracks_and_drains_tasks() -> None:
    registry = TrackedTaskRegistry()
    started = asyncio.Event()

    async def _forever() -> None:
        started.set()
        await asyncio.sleep(3600)

    task = registry.spawn("forever", _forever(), group="periodic")
    await started.wait()
    assert registry.active_count() == 1
    assert registry.active_count(group="periodic") == 1
    assert registry.active_count(group="other") == 0

    await registry.drain(timeout=1.0)

    assert task.cancelled()
    assert registry.active_count() == 0


@pytest.mark.asyncio
async def test_completed_task_leaves_the_registry() -> None:
    registry = TrackedTaskRegistry()

    async def _quick() -> str:
        return "done"

    task = registry.spawn("quick", _quick())
    assert await task == "done"
    # Let the done callback run.
    await asyncio.sleep(0)

    assert registry.active_count() == 0


@pytest.mark.asyncio
async def test_failing_task_exception_is_consumed() -> None:
    registry = TrackedTaskRegistry()

    async def _boom() -> None:
        raise RuntimeError("boom")

    task = registry.spawn("boom", _boom())
    with pytest.raises(RuntimeError):
        await task
    await asyncio.sleep(0)

    # Exception was retrieved by the done callback; draining again is a no-op.
    assert registry.active_count() == 0
    await registry.drain(timeout=0.1)


@pytest.mark.asyncio
async def test_drain_is_idempotent_and_safe_when_empty() -> None:
    registry = TrackedTaskRegistry()

    await registry.drain()
    await registry.drain(timeout=0.1)

    assert registry.active_count() == 0


@pytest.mark.asyncio
async def test_track_adopts_external_task() -> None:
    registry = TrackedTaskRegistry()

    async def _forever() -> None:
        await asyncio.sleep(3600)

    task = asyncio.create_task(_forever(), name="external")
    assert registry.track(task, group="dispatch") is task
    await asyncio.sleep(0)
    assert registry.active_count(group="dispatch") == 1

    await registry.drain(timeout=1.0)

    assert task.cancelled()
