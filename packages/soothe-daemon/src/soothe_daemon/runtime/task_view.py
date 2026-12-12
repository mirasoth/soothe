"""Read-model projection of daemon background work (cron jobs + loops).

Aggregates existing authorities only — the cron store, the loop metadata
rows, and the in-memory active-turn sets. Nothing here is a source of
truth; every field is derived, so the projection can be rebuilt at any
time without state migration.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

# Snapshot caps: the panel is an operator surface, not an archive browser.
_MAX_JOBS = 50
_MAX_LOOPS = 50


def _iso(value: Any) -> str | None:
    """Render a datetime-like value as ISO 8601, tolerating None/str."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _job_to_task(job: Any, *, loop_live: bool) -> dict[str, Any]:
    """Project a CronJob into a task record."""
    return {
        "task_id": f"cron:{job.id}",
        "kind": "cron_job",
        "job_id": job.id,
        "status": str(getattr(job.status, "value", job.status)),
        "title": job.description,
        "schedule_kind": str(getattr(job.schedule_kind, "value", job.schedule_kind)),
        "schedule_value": job.schedule_value,
        "recurring": job.is_recurring(),
        "next_run": _iso(job.next_run),
        "last_run": _iso(job.last_run),
        "run_count": int(job.run_count or 0),
        "priority": int(job.priority or 0),
        "loop_id": job.last_loop_id,
        "loop_live": loop_live,
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
    }


def _loop_row_to_task(row: dict[str, Any], *, live: bool) -> dict[str, Any]:
    """Project a loop metadata row into a task record."""
    loop_id = str(row.get("loop_id") or "")
    return {
        "task_id": f"loop:{loop_id}",
        "kind": "loop",
        "loop_id": loop_id,
        "status": str(row.get("status") or "unknown"),
        "title": str(row.get("resume_topic") or row.get("client_workspace") or ""),
        "live": live,
        "goals": int(row.get("total_goals_completed") or 0),
        "duration_ms": int(row.get("total_duration_ms") or 0),
        "human_messages": int(row.get("human_message_count") or 0),
        "ai_messages": int(row.get("ai_message_count") or 0),
        "client_workspace": row.get("client_workspace"),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


async def build_task_snapshot(daemon: Any, *, limit: int = _MAX_JOBS) -> dict[str, Any]:
    """Build one `task_snapshot` RPC result.

    Args:
        daemon: `SootheDaemon` instance (cron service, persistence manager,
            active-turn sets).
        limit: Per-section row cap.

    Returns:
        Dict with `daemon_id`, `generated_at`, `tasks`, and `totals`. Every
        source failure degrades to an empty section — a snapshot must never
        fail the RPC.
    """
    from soothe_daemon.cron.models import DEFAULT_CRON_USER_ID

    section_limit = max(1, min(int(limit), _MAX_JOBS))
    tasks: list[dict[str, Any]] = []

    cron = getattr(daemon, "_cron_service", None)
    jobs: list[Any] = []
    if cron is not None:
        try:
            jobs = list(await cron.list_jobs(DEFAULT_CRON_USER_ID)) or []
        except Exception:
            logger.warning("task_snapshot: cron job listing failed", exc_info=True)
            jobs = []

    loop_live_ids: set[str] = set(getattr(daemon, "_active_stream_loop_ids", ()) or ())
    jobs = sorted(
        jobs,
        key=lambda j: str(getattr(j, "updated_at", "") or ""),
        reverse=True,
    )[:section_limit]
    for job in jobs:
        last_loop = getattr(job, "last_loop_id", None)
        tasks.append(_job_to_task(job, loop_live=bool(last_loop and last_loop in loop_live_ids)))

    loops: list[dict[str, Any]] = []
    persistence = getattr(daemon, "_persistence_manager", None)
    if persistence is not None:
        try:
            loops = list(await persistence.list_loops(limit=section_limit, exclude_empty=False))
        except Exception:
            logger.warning("task_snapshot: loop listing failed", exc_info=True)
            loops = []

    loop_tasks = [
        _loop_row_to_task(row, live=str(row.get("loop_id") or "") in loop_live_ids) for row in loops
    ]
    loop_tasks.sort(key=lambda t: str(t["updated_at"] or ""), reverse=True)
    # Stable partition: live loops first, recency preserved within groups.
    loop_tasks.sort(key=lambda t: not t["live"])
    # Enforce the cap here too: the projection must stay bounded even if the
    # persistence layer returns more rows than requested.
    loop_tasks = loop_tasks[:section_limit]
    tasks.extend(loop_tasks)

    daemon_id = ""
    info = getattr(daemon, "daemon_info", None)
    if callable(info):
        daemon_id = str(info().get("daemon_id") or "")

    return {
        "daemon_id": daemon_id,
        "generated_at": datetime.now(tz=UTC).isoformat(),
        "tasks": tasks,
        "totals": {
            "jobs": len(jobs),
            "loops": len(loop_tasks),
            "live_loops": sum(1 for t in loop_tasks if t["live"]),
        },
    }


__all__ = ["build_task_snapshot"]
