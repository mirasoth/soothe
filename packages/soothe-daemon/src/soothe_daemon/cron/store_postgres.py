"""PostgreSQL CronJobStore — used when persistence.default_backend=postgresql."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from soothe_daemon.cron.models import CronJob, JobStatus, ScheduleKind

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cron_jobs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    description TEXT NOT NULL,
    schedule_kind TEXT NOT NULL,
    schedule_value TEXT NOT NULL,
    end_condition TEXT,
    priority INTEGER DEFAULT 50,
    status TEXT DEFAULT 'pending',
    next_run TEXT NOT NULL,
    last_loop_id TEXT,
    last_run TEXT,
    run_count INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cron_jobs_user_status ON cron_jobs(user_id, status);
CREATE INDEX IF NOT EXISTS idx_cron_jobs_next_run ON cron_jobs(next_run) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS cron_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class PostgresCronJobStore:
    """PostgreSQL-backed persistence for cron jobs (async API matches CronJobStore)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: Any | None = None
        self._closed = False
        self._init_lock = asyncio.Lock()
        self._writer_lock = asyncio.Lock()
        self._ops = asyncio.Condition()
        self._active_ops = 0
        logger.info("PostgresCronJobStore initialized: dsn_db=metadata")

    async def _ensure_pool(self) -> Any:
        if self._pool is not None:
            return self._pool
        async with self._init_lock:
            if self._pool is not None:
                return self._pool
            if self._closed:
                raise RuntimeError("PostgresCronJobStore is closed")
            await asyncio.to_thread(self._open_pool_sync)
            return self._pool

    @asynccontextmanager
    async def _operation(self) -> AsyncIterator[Any]:
        """Gate one store operation: `close()` waits for it and refuses new ones."""
        async with self._ops:
            if self._closed:
                raise RuntimeError("PostgresCronJobStore is closed")
            self._active_ops += 1
        try:
            yield await self._ensure_pool()
        finally:
            async with self._ops:
                self._active_ops -= 1
                if self._active_ops == 0:
                    self._ops.notify_all()

    def _open_pool_sync(self) -> None:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        pool = ConnectionPool(
            conninfo=self._dsn,
            min_size=1,
            max_size=4,
            open=True,
            kwargs={"autocommit": False, "row_factory": dict_row},
        )
        with pool.connection() as conn:
            with conn.cursor() as cur:
                for statement in (s.strip() for s in _SCHEMA.split(";") if s.strip()):
                    cur.execute(statement)
                # Existing databases created before `last_loop_id` need the
                # column added; CREATE TABLE IF NOT EXISTS does not migrate.
                cur.execute(
                    """
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'cron_jobs' AND column_name = 'last_loop_id'
                    """
                )
                if cur.fetchone() is None:
                    cur.execute("ALTER TABLE cron_jobs ADD COLUMN last_loop_id TEXT")
            conn.commit()
        self._pool = pool

    async def create(self, job: CronJob) -> CronJob:
        async with self._writer_lock, self._operation() as pool:
            now = datetime.now(tz=UTC)
            job.created_at = now
            job.updated_at = now
            data = job.to_dict()
            await asyncio.to_thread(self._create_sync, pool, data)
            logger.info("Created cron job: id=%s user=%s", job.id, job.user_id)
            return job

    def _create_sync(self, pool: Any, data: dict[str, Any]) -> None:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO cron_jobs (
                        id, user_id, description, schedule_kind, schedule_value,
                        end_condition, priority, status, next_run, last_loop_id,
                        last_run, run_count, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        data["id"],
                        data["user_id"],
                        data["description"],
                        data["schedule_kind"],
                        data["schedule_value"],
                        data["end_condition"],
                        data["priority"],
                        data["status"],
                        data["next_run"],
                        data.get("last_loop_id"),
                        data["last_run"],
                        data["run_count"],
                        data["created_at"],
                        data["updated_at"],
                    ),
                )
            conn.commit()

    async def get(self, job_id: str) -> CronJob | None:
        async with self._operation() as pool:
            row = await asyncio.to_thread(self._get_sync, pool, job_id)
        return self._row_to_job(row) if row else None

    def _get_sync(self, pool: Any, job_id: str) -> dict[str, Any] | None:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM cron_jobs WHERE id = %s", (job_id,))
                return cur.fetchone()

    async def list_by_user(
        self,
        user_id: str,
        status: JobStatus | str | None = None,
    ) -> list[CronJob]:
        status_val = status.value if isinstance(status, JobStatus) else status
        async with self._operation() as pool:
            rows = await asyncio.to_thread(self._list_by_user_sync, pool, user_id, status_val)
        return [self._row_to_job(row) for row in rows]

    def _list_by_user_sync(
        self, pool: Any, user_id: str, status: str | None
    ) -> list[dict[str, Any]]:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                if status:
                    cur.execute(
                        "SELECT * FROM cron_jobs WHERE user_id = %s AND status = %s ORDER BY next_run",
                        (user_id, status),
                    )
                else:
                    cur.execute(
                        "SELECT * FROM cron_jobs WHERE user_id = %s ORDER BY next_run",
                        (user_id,),
                    )
                return list(cur.fetchall())

    async def list_pending(self) -> list[CronJob]:
        async with self._operation() as pool:
            rows = await asyncio.to_thread(self._list_pending_sync, pool)
        return [self._row_to_job(row) for row in rows]

    def _list_pending_sync(self, pool: Any) -> list[dict[str, Any]]:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM cron_jobs WHERE status = 'pending' ORDER BY next_run",
                )
                return list(cur.fetchall())

    async def list_running(self) -> list[CronJob]:
        """List all jobs currently marked running."""
        async with self._operation() as pool:
            rows = await asyncio.to_thread(self._list_running_sync, pool)
        return [self._row_to_job(row) for row in rows]

    def _list_running_sync(self, pool: Any) -> list[dict[str, Any]]:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM cron_jobs WHERE status = 'running' ORDER BY next_run",
                )
                return list(cur.fetchall())

    async def list_cancelling(self) -> list[CronJob]:
        """List all jobs currently marked cancelling."""
        async with self._operation() as pool:
            rows = await asyncio.to_thread(self._list_cancelling_sync, pool)
        return [self._row_to_job(row) for row in rows]

    def _list_cancelling_sync(self, pool: Any) -> list[dict[str, Any]]:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM cron_jobs WHERE status = 'cancelling' ORDER BY next_run",
                )
                return list(cur.fetchall())

    async def set_last_loop_id(self, job_id: str, loop_id: str) -> bool:
        """Record the loop created by the most recent dispatch of `job_id`."""
        async with self._writer_lock, self._operation() as pool:
            now = datetime.now(tz=UTC).isoformat()
            return await asyncio.to_thread(self._set_last_loop_id_sync, pool, job_id, loop_id, now)

    def _set_last_loop_id_sync(self, pool: Any, job_id: str, loop_id: str, updated_at: str) -> bool:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE cron_jobs SET last_loop_id = %s, updated_at = %s WHERE id = %s",
                    (loop_id, updated_at, job_id),
                )
                updated = cur.rowcount > 0
            conn.commit()
            return updated

    async def get_meta(self, key: str) -> str | None:
        """Return the stored value for a service metadata key, or None."""
        async with self._operation() as pool:
            return await asyncio.to_thread(self._get_meta_sync, pool, key)

    def _get_meta_sync(self, pool: Any, key: str) -> str | None:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM cron_meta WHERE key = %s", (key,))
                row = cur.fetchone()
                return row["value"] if row else None

    async def set_meta(self, key: str, value: str) -> None:
        """Upsert a service metadata key (e.g. the schedule timezone snapshot)."""
        async with self._writer_lock, self._operation() as pool:
            await asyncio.to_thread(self._set_meta_sync, pool, key, value)

    def _set_meta_sync(self, pool: Any, key: str, value: str) -> None:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO cron_meta (key, value) VALUES (%s, %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                    """,
                    (key, value),
                )
            conn.commit()

    async def find_active_duplicate(
        self,
        user_id: str,
        *,
        description: str,
        schedule_kind: ScheduleKind | str,
        schedule_value: str,
    ) -> CronJob | None:
        from soothe_daemon.cron.models import cron_descriptions_equivalent

        kind_val = schedule_kind.value if isinstance(schedule_kind, ScheduleKind) else schedule_kind
        async with self._operation() as pool:
            rows = await asyncio.to_thread(
                self._find_active_by_schedule_sync,
                pool,
                user_id,
                kind_val,
                schedule_value,
            )
        for row in rows:
            job = self._row_to_job(row)
            if cron_descriptions_equivalent(job.description, description):
                return job
        return None

    def _find_active_by_schedule_sync(
        self,
        pool: Any,
        user_id: str,
        schedule_kind: str,
        schedule_value: str,
    ) -> list[dict[str, Any]]:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM cron_jobs
                    WHERE user_id = %s
                      AND schedule_kind = %s
                      AND schedule_value = %s
                      AND status IN ('pending', 'running')
                    ORDER BY created_at
                    """,
                    (user_id, schedule_kind, schedule_value),
                )
                return list(cur.fetchall())

    async def update_status(
        self,
        job_id: str,
        status: JobStatus | str,
        last_run: datetime | None = None,
    ) -> bool:
        async with self._writer_lock, self._operation() as pool:
            now = datetime.now(tz=UTC).isoformat()
            status_val = status.value if isinstance(status, JobStatus) else status
            last_run_val = last_run.isoformat() if last_run else None
            result = await asyncio.to_thread(
                self._update_status_sync, pool, job_id, status_val, now, last_run_val
            )
            if result:
                logger.info("Updated cron job status: id=%s status=%s", job_id, status_val)
            return result

    def _update_status_sync(
        self,
        pool: Any,
        job_id: str,
        status: str,
        updated_at: str,
        last_run: str | None,
    ) -> bool:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                if last_run:
                    cur.execute(
                        """
                        UPDATE cron_jobs
                        SET status = %s, updated_at = %s, last_run = %s
                        WHERE id = %s
                        """,
                        (status, updated_at, last_run, job_id),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE cron_jobs
                        SET status = %s, updated_at = %s
                        WHERE id = %s
                        """,
                        (status, updated_at, job_id),
                    )
                updated = cur.rowcount > 0
            conn.commit()
            return updated

    async def update_next_run(
        self,
        job_id: str,
        next_run: datetime,
        run_count: int,
    ) -> bool:
        async with self._writer_lock, self._operation() as pool:
            now = datetime.now(tz=UTC).isoformat()
            result = await asyncio.to_thread(
                self._update_next_run_sync,
                pool,
                job_id,
                next_run.isoformat(),
                run_count,
                now,
            )
            if result:
                logger.debug("Updated cron job next_run: id=%s next_run=%s", job_id, next_run)
            return result

    def _update_next_run_sync(
        self,
        pool: Any,
        job_id: str,
        next_run: str,
        run_count: int,
        updated_at: str,
    ) -> bool:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE cron_jobs
                    SET next_run = %s, run_count = %s, status = 'pending', updated_at = %s
                    WHERE id = %s
                    """,
                    (next_run, run_count, updated_at, job_id),
                )
                updated = cur.rowcount > 0
            conn.commit()
            return updated

    async def get_due_jobs(self, now: datetime | None = None) -> list[CronJob]:
        now = now or datetime.now(tz=UTC)
        async with self._operation() as pool:
            rows = await asyncio.to_thread(self._get_due_jobs_sync, pool, now.isoformat())
        return [self._row_to_job(row) for row in rows]

    def _get_due_jobs_sync(self, pool: Any, now_iso: str) -> list[dict[str, Any]]:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM cron_jobs
                    WHERE status = 'pending' AND next_run <= %s
                    ORDER BY next_run
                    """,
                    (now_iso,),
                )
                return list(cur.fetchall())

    async def delete(self, job_id: str) -> bool:
        async with self._writer_lock, self._operation() as pool:
            result = await asyncio.to_thread(self._delete_sync, pool, job_id)
            if result:
                logger.info("Deleted cron job: id=%s", job_id)
            return result

    def _delete_sync(self, pool: Any, job_id: str) -> bool:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM cron_jobs WHERE id = %s", (job_id,))
                deleted = cur.rowcount > 0
            conn.commit()
            return deleted

    async def count_by_user(self, user_id: str) -> int:
        async with self._operation() as pool:
            return await asyncio.to_thread(self._count_by_user_sync, pool, user_id)

    def _count_by_user_sync(self, pool: Any, user_id: str) -> int:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS c FROM cron_jobs WHERE user_id = %s", (user_id,))
                row = cur.fetchone()
                return int(row["c"]) if row else 0

    def _row_to_job(self, row: dict[str, Any]) -> CronJob:
        return CronJob(
            id=row["id"],
            user_id=row["user_id"],
            description=row["description"],
            schedule_kind=ScheduleKind(row["schedule_kind"]),
            schedule_value=row["schedule_value"],
            end_condition=row["end_condition"],
            priority=row["priority"],
            status=JobStatus(row["status"]),
            next_run=datetime.fromisoformat(row["next_run"]),
            last_loop_id=row.get("last_loop_id") or None,
            last_run=datetime.fromisoformat(row["last_run"]) if row["last_run"] else None,
            run_count=row["run_count"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    async def close(self) -> None:
        """Close the pool once every in-flight read and write has finished.

        Operations started after this point raise instead of reopening a pool
        nobody will close again.
        """
        async with self._writer_lock:
            async with self._ops:
                self._closed = True
                await self._ops.wait_for(lambda: self._active_ops == 0)
                pool = self._pool
                self._pool = None
            if pool is not None:
                await asyncio.to_thread(pool.close)
        logger.info("PostgresCronJobStore connections closed")


__all__ = ["PostgresCronJobStore"]
