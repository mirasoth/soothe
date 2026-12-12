"""Unit tests for cron job lifecycle: reschedule, cancel propagation, sweep (IG-836)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe_daemon.cron.models import (
    DEFAULT_CRON_USER_ID,
    CronJob,
    JobStatus,
    ScheduleKind,
)
from soothe_daemon.cron.service import CronService
from soothe_daemon.cron.store import CronJobStore


def _mock_config() -> MagicMock:
    cfg = MagicMock()
    cfg.agent.rail.default_rail = "feature-dev"
    cfg.cron.max_jobs = 100
    cfg.cron.poll_interval = 60
    cfg.cron.extraction_model = "fast"
    cfg.cron.extraction_timeout = 30
    cfg.cron.default_priority = 50
    cfg.cron.timezone = "UTC"
    cfg.cron.enable_builtin_jobs = False
    return cfg


@pytest.fixture
def temp_store(tmp_path) -> CronJobStore:
    return CronJobStore(db_path=str(tmp_path / "cron.db"), reader_pool_size=1)


def _recurring_job(job_id: str = "rec001", **overrides) -> CronJob:
    base = {
        "id": job_id,
        "user_id": DEFAULT_CRON_USER_ID,
        "description": "nightly backup",
        "schedule_kind": ScheduleKind.CRON,
        "schedule_value": "0 3 * * *",
        "status": JobStatus.RUNNING,
        "next_run": datetime.now(tz=UTC) - timedelta(minutes=5),
    }
    base.update(overrides)
    return CronJob(**base)


def _one_shot_job(job_id: str = "once01", **overrides) -> CronJob:
    base = {
        "id": job_id,
        "user_id": DEFAULT_CRON_USER_ID,
        "description": "one-shot reminder",
        "schedule_kind": ScheduleKind.DELAY,
        "schedule_value": "1h",
        "status": JobStatus.COMPLETED,
        "next_run": datetime.now(tz=UTC) - timedelta(minutes=5),
    }
    base.update(overrides)
    return CronJob(**base)


# ── goal-boundary callback ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_recurring_job_reschedules_at_goal_boundary(temp_store: CronJobStore) -> None:
    """A recurring job in `running` is re-pended with a fresh next_run."""
    svc = CronService(config=_mock_config(), store=temp_store)
    job = await temp_store.create(_recurring_job())

    await svc.handle_goal_completion(job.id, success=True)

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.PENDING
    assert updated.run_count == 1
    assert updated.next_run > datetime.now(tz=UTC)
    await svc.stop()


@pytest.mark.asyncio
async def test_recurring_job_completes_when_schedule_is_exhausted(
    temp_store: CronJobStore,
) -> None:
    """A recurring job whose end condition has passed completes instead of rescheduling."""
    svc = CronService(config=_mock_config(), store=temp_store)
    job = await temp_store.create(
        _recurring_job(end_condition="until 2000-01-01T00:00:00"),
    )

    await svc.handle_goal_completion(job.id, success=True)

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.COMPLETED
    await svc.stop()


@pytest.mark.asyncio
async def test_cancelling_job_finalizes_at_goal_boundary(temp_store: CronJobStore) -> None:
    """A cancelling row becomes cancelled when its interrupted turn ends."""
    svc = CronService(config=_mock_config(), store=temp_store)
    job = await temp_store.create(_recurring_job(status=JobStatus.CANCELLING))

    await svc.handle_goal_completion(job.id, success=False)

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.CANCELLED
    await svc.stop()


@pytest.mark.asyncio
async def test_one_shot_failure_corrected_to_failed(temp_store: CronJobStore) -> None:
    """A one-shot job dispatched as `completed` is corrected to `failed`."""
    svc = CronService(config=_mock_config(), store=temp_store)
    job = await temp_store.create(_one_shot_job())

    await svc.handle_goal_completion(job.id, success=False)

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.FAILED
    await svc.stop()


@pytest.mark.asyncio
async def test_one_shot_success_keeps_completed(temp_store: CronJobStore) -> None:
    """A successful one-shot dispatch keeps its terminal `completed` status."""
    svc = CronService(config=_mock_config(), store=temp_store)
    job = await temp_store.create(_one_shot_job())

    await svc.handle_goal_completion(job.id, success=True)

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.COMPLETED
    await svc.stop()


@pytest.mark.asyncio
async def test_goal_completion_for_unknown_job_is_noop(temp_store: CronJobStore) -> None:
    """An unknown job id must not raise."""
    svc = CronService(config=_mock_config(), store=temp_store)

    await svc.handle_goal_completion("missing", success=True)

    await svc.stop()


# ── cancel propagation ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cancel_running_job_with_active_turn_enters_cancelling(
    temp_store: CronJobStore,
) -> None:
    """An active turn is interrupted and the row waits in `cancelling`."""
    hook = AsyncMock(return_value=True)
    svc = CronService(config=_mock_config(), store=temp_store, loop_cancel_hook=hook)
    job = await temp_store.create(_recurring_job(last_loop_id="loop-abc"))

    assert await svc.cancel_job(job.id, DEFAULT_CRON_USER_ID) is True

    hook.assert_awaited_once_with("loop-abc")
    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.CANCELLING
    await svc.stop()


@pytest.mark.asyncio
async def test_cancel_running_job_with_idle_loop_finalizes(temp_store: CronJobStore) -> None:
    """No active turn means the row finalizes immediately."""
    hook = AsyncMock(return_value=False)
    svc = CronService(config=_mock_config(), store=temp_store, loop_cancel_hook=hook)
    job = await temp_store.create(_recurring_job(last_loop_id="loop-abc"))

    assert await svc.cancel_job(job.id, DEFAULT_CRON_USER_ID) is True

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.CANCELLED
    await svc.stop()


@pytest.mark.asyncio
async def test_cancel_running_job_without_hook_finalizes(temp_store: CronJobStore) -> None:
    """Without a cancel hook the row finalizes immediately."""
    svc = CronService(config=_mock_config(), store=temp_store)
    job = await temp_store.create(_recurring_job(last_loop_id="loop-abc"))

    assert await svc.cancel_job(job.id, DEFAULT_CRON_USER_ID) is True

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.CANCELLED
    await svc.stop()


@pytest.mark.asyncio
async def test_cancel_running_job_without_loop_id_finalizes(temp_store: CronJobStore) -> None:
    """A running row with no recorded loop finalizes without calling the hook."""
    hook = AsyncMock(return_value=True)
    svc = CronService(config=_mock_config(), store=temp_store, loop_cancel_hook=hook)
    job = await temp_store.create(_recurring_job())

    assert await svc.cancel_job(job.id, DEFAULT_CRON_USER_ID) is True

    hook.assert_not_awaited()
    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.CANCELLED
    await svc.stop()


@pytest.mark.asyncio
async def test_cancel_hook_failure_finalizes(temp_store: CronJobStore) -> None:
    """A raising hook must not strand the row in `cancelling`."""
    hook = AsyncMock(side_effect=RuntimeError("boom"))
    svc = CronService(config=_mock_config(), store=temp_store, loop_cancel_hook=hook)
    job = await temp_store.create(_recurring_job(last_loop_id="loop-abc"))

    assert await svc.cancel_job(job.id, DEFAULT_CRON_USER_ID) is True

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.CANCELLED
    await svc.stop()


@pytest.mark.asyncio
async def test_cancel_rejects_terminal_and_foreign_jobs(temp_store: CronJobStore) -> None:
    """Terminal rows and other users' jobs are refused."""
    svc = CronService(config=_mock_config(), store=temp_store)
    job = await temp_store.create(_recurring_job(status=JobStatus.COMPLETED))

    assert await svc.cancel_job(job.id, DEFAULT_CRON_USER_ID) is False
    assert await svc.cancel_job(job.id, "other-user") is False
    await svc.stop()


# ── stale-cancelling sweep ─────────────────────────────────────────────


async def _backdate_row(store: CronJobStore, job_id: str, updated_at: datetime) -> None:
    await store._runtime.run_write(
        lambda conn: conn.execute(
            "UPDATE cron_jobs SET updated_at = ? WHERE id = ?",
            (updated_at.isoformat(), job_id),
        )
    )


@pytest.mark.asyncio
async def test_sweep_finalizes_stale_cancelling_row(temp_store: CronJobStore) -> None:
    """A cancelling row from a previous process never gets its boundary callback."""
    svc = CronService(config=_mock_config(), store=temp_store)
    job = await temp_store.create(_recurring_job(status=JobStatus.CANCELLING))
    await _backdate_row(temp_store, job.id, datetime.now(tz=UTC) - timedelta(hours=2))

    await svc._sweep_stale_running_jobs(datetime.now(tz=UTC))

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.CANCELLED
    await svc.stop()


@pytest.mark.asyncio
async def test_sweep_keeps_fresh_cancelling_row(temp_store: CronJobStore) -> None:
    """A cancelling row written after daemon start is left for its callback."""
    svc = CronService(config=_mock_config(), store=temp_store)
    job = await temp_store.create(_recurring_job(status=JobStatus.CANCELLING))

    await svc._sweep_stale_running_jobs(datetime.now(tz=UTC) - timedelta(hours=1))

    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.CANCELLING
    await svc.stop()


# ── dispatch linkage + migration ───────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_records_last_loop_id(temp_store: CronJobStore) -> None:
    """Dispatch records the created loop so cancel can reach the turn."""
    loop_input_dispatcher = MagicMock()
    loop_input_dispatcher.enqueue = AsyncMock()
    persistence_manager = MagicMock()
    persistence_manager.register_loop = AsyncMock()
    persistence_manager.update_loop_metadata = AsyncMock()
    persistence_manager.increment_loop_message_count = AsyncMock()

    svc = CronService(
        config=_mock_config(),
        store=temp_store,
        loop_input_dispatcher=loop_input_dispatcher,
        persistence_manager=persistence_manager,
    )
    job = await temp_store.create(
        _recurring_job(status=JobStatus.PENDING),
    )

    await svc._tick()

    enqueue_call = loop_input_dispatcher.enqueue.call_args
    dispatched_loop_id = enqueue_call.args[0]
    updated = await temp_store.get(job.id)
    assert updated is not None
    assert updated.status == JobStatus.RUNNING
    assert updated.last_loop_id == dispatched_loop_id
    await svc.stop()


@pytest.mark.asyncio
async def test_store_migrates_legacy_table_without_last_loop_id(tmp_path) -> None:
    """A pre-`last_loop_id` database is migrated in place and stays readable."""
    db_path = str(tmp_path / "legacy.db")
    now = datetime.now(tz=UTC)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE cron_jobs (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            description TEXT NOT NULL,
            schedule_kind TEXT NOT NULL,
            schedule_value TEXT NOT NULL,
            end_condition TEXT,
            priority INTEGER DEFAULT 50,
            status TEXT DEFAULT 'pending',
            next_run TEXT NOT NULL,
            last_run TEXT,
            run_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO cron_jobs (id, user_id, description, schedule_kind, schedule_value,"
        " status, next_run, run_count, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "legacy1",
            DEFAULT_CRON_USER_ID,
            "nightly backup",
            ScheduleKind.CRON.value,
            "0 3 * * *",
            JobStatus.PENDING.value,
            now.isoformat(),
            0,
            now.isoformat(),
            now.isoformat(),
        ),
    )
    conn.commit()
    conn.close()

    store = CronJobStore(db_path=db_path, reader_pool_size=1)
    job = await store.get("legacy1")
    assert job is not None
    assert job.last_loop_id is None

    assert await store.set_last_loop_id("legacy1", "loop-xyz") is True
    migrated = await store.get("legacy1")
    assert migrated is not None
    assert migrated.last_loop_id == "loop-xyz"
    await store.close()
