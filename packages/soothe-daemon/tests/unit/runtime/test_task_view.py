"""Unit tests for the daemon background-task read model (IG-836)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from soothe_daemon.cron.models import DEFAULT_CRON_USER_ID, JobStatus, ScheduleKind
from soothe_daemon.runtime.task_view import build_task_snapshot


def _job(
    job_id: str = "job1",
    *,
    status: JobStatus = JobStatus.PENDING,
    last_loop_id: str | None = None,
    updated_at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=job_id,
        user_id=DEFAULT_CRON_USER_ID,
        description=f"task {job_id}",
        schedule_kind=ScheduleKind.CRON,
        schedule_value="0 3 * * *",
        status=status,
        next_run=datetime.now(tz=UTC) + timedelta(hours=1),
        last_loop_id=last_loop_id,
        last_run=None,
        run_count=2,
        priority=50,
        created_at=datetime.now(tz=UTC) - timedelta(days=1),
        updated_at=updated_at or datetime.now(tz=UTC),
        is_recurring=lambda: True,
    )


def _loop_row(loop_id: str, *, updated_at: datetime, **extra: Any) -> dict[str, Any]:
    row = {
        "loop_id": loop_id,
        "status": "idle",
        "resume_topic": f"topic {loop_id}",
        "total_goals_completed": 3,
        "total_duration_ms": 1500,
        "human_message_count": 2,
        "ai_message_count": 4,
        "client_workspace": "/tmp/ws",
        "created_at": (updated_at - timedelta(hours=1)).isoformat(),
        "updated_at": updated_at.isoformat(),
    }
    row.update(extra)
    return row


class _Cron:
    def __init__(self, jobs: list[Any]) -> None:
        self._jobs = jobs

    async def list_jobs(self, user_id: str) -> list[Any]:  # noqa: ARG002
        return list(self._jobs)


class _Persistence:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.calls: list[dict[str, Any]] = []

    async def list_loops(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(kwargs)
        return list(self._rows)


def _daemon(*, jobs: list[Any], rows: list[dict[str, Any]], live: set[str]) -> SimpleNamespace:
    return SimpleNamespace(
        _cron_service=_Cron(jobs),
        _persistence_manager=_Persistence(rows),
        _active_stream_loop_ids=live,
        daemon_info=lambda: {"daemon_id": "daemon-1"},
    )


@pytest.mark.asyncio
async def test_snapshot_projects_jobs_and_loops() -> None:
    now = datetime.now(tz=UTC)
    daemon = _daemon(
        jobs=[_job("job1", last_loop_id="loop-live")],
        rows=[_loop_row("loop-live", updated_at=now, status="running")],
        live={"loop-live"},
    )

    snapshot = await build_task_snapshot(daemon, limit=10)

    assert snapshot["daemon_id"] == "daemon-1"
    assert snapshot["generated_at"]
    assert snapshot["totals"] == {"jobs": 1, "loops": 1, "live_loops": 1}

    job_task = next(t for t in snapshot["tasks"] if t["kind"] == "cron_job")
    assert job_task["task_id"] == "cron:job1"
    assert job_task["job_id"] == "job1"
    assert job_task["status"] == JobStatus.PENDING.value
    assert job_task["recurring"] is True
    assert job_task["loop_id"] == "loop-live"
    assert job_task["loop_live"] is True
    assert job_task["run_count"] == 2

    loop_task = next(t for t in snapshot["tasks"] if t["kind"] == "loop")
    assert loop_task["task_id"] == "loop:loop-live"
    assert loop_task["live"] is True
    assert loop_task["goals"] == 3
    assert loop_task["duration_ms"] == 1500
    assert loop_task["human_messages"] == 2
    assert loop_task["ai_messages"] == 4


@pytest.mark.asyncio
async def test_snapshot_orders_live_loops_first_then_by_recency() -> None:
    now = datetime.now(tz=UTC)
    daemon = _daemon(
        jobs=[],
        rows=[
            _loop_row("loop-old", updated_at=now - timedelta(hours=3)),
            _loop_row("loop-live", updated_at=now - timedelta(hours=2)),
            _loop_row("loop-new", updated_at=now),
        ],
        live={"loop-live"},
    )

    snapshot = await build_task_snapshot(daemon, limit=10)

    ordered = [t["loop_id"] for t in snapshot["tasks"]]
    assert ordered == ["loop-live", "loop-new", "loop-old"]
    assert snapshot["totals"]["live_loops"] == 1


@pytest.mark.asyncio
async def test_snapshot_caps_each_section() -> None:
    now = datetime.now(tz=UTC)
    jobs = [_job(f"job{i}", updated_at=now - timedelta(minutes=i)) for i in range(5)]
    rows = [_loop_row(f"loop{i}", updated_at=now - timedelta(minutes=i)) for i in range(5)]
    daemon = _daemon(jobs=jobs, rows=rows, live=set())

    snapshot = await build_task_snapshot(daemon, limit=2)

    assert snapshot["totals"]["jobs"] == 2
    assert snapshot["totals"]["loops"] == 2
    assert len(snapshot["tasks"]) == 4


@pytest.mark.asyncio
async def test_snapshot_degrades_when_sources_fail() -> None:
    class _BrokenCron:
        async def list_jobs(self, user_id: str) -> list[Any]:  # noqa: ARG002
            raise RuntimeError("cron down")

    class _BrokenPersistence:
        async def list_loops(self, **kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("db down")

    daemon = SimpleNamespace(
        _cron_service=_BrokenCron(),
        _persistence_manager=_BrokenPersistence(),
        _active_stream_loop_ids=set(),
    )

    snapshot = await build_task_snapshot(daemon)

    assert snapshot["tasks"] == []
    assert snapshot["totals"] == {"jobs": 0, "loops": 0, "live_loops": 0}
    assert snapshot["daemon_id"] == ""


@pytest.mark.asyncio
async def test_snapshot_without_sources_is_empty() -> None:
    snapshot = await build_task_snapshot(SimpleNamespace())

    assert snapshot["tasks"] == []
    assert snapshot["totals"] == {"jobs": 0, "loops": 0, "live_loops": 0}
