"""PostgreSQL persistence backend for the Context Engine."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from soothe.context.errors import LedgerCorruptionError
from soothe.context.models import GoalStepDAG, GoalStepDAGSnapshot

if TYPE_CHECKING:
    from soothe.config import SootheConfig

logger = logging.getLogger(__name__)

_SELECT_DAG_SQL = "SELECT dag_json FROM ce_dag WHERE loop_id = %s"
_SELECT_LEDGER_SQL = "SELECT ledger_json FROM ce_ledger WHERE loop_id = %s"
_DELETE_DAG_SQL = "DELETE FROM ce_dag WHERE loop_id = %s"
_DELETE_LEDGER_SQL = "DELETE FROM ce_ledger WHERE loop_id = %s"


class PgsqlContextPersistence:
    """PostgreSQL-backed persistence for ContextEngine."""

    def __init__(
        self,
        loop_id: str,
        *,
        config: SootheConfig | None = None,
    ) -> None:
        """Initialize with loop_id and optional SootheConfig for lazy writer/pool."""
        self._loop_id = loop_id
        self._config = config
        self._loop_writer: Any = None
        self._pool_wrapper: Any = None

    async def _ensure_loop_writer(self) -> Any:
        if self._loop_writer is not None:
            return self._loop_writer
        if self._config is None:
            msg = "PgsqlContextPersistence requires SootheConfig"
            raise RuntimeError(msg)
        from soothe.persistence.loop_writer import LoopPersistenceWriter

        writer = await LoopPersistenceWriter.get_shared_instance(self._config)
        if writer is None:
            msg = "Loop persistence writer unavailable for PostgreSQL CE backend"
            raise RuntimeError(msg)
        self._loop_writer = writer
        return self._loop_writer

    async def _shared_pool(self) -> Any:
        if self._config is None:
            msg = "PgsqlContextPersistence requires SootheConfig"
            raise RuntimeError(msg)
        wrapper = self._pool_wrapper
        if wrapper is None:
            from soothe.sloop.checkpoints.shared_pool import SharedPostgreSQLPool

            wrapper = await SharedPostgreSQLPool.get_shared_instance(self._config)
            if wrapper is None:
                msg = "Shared PostgreSQL pool unavailable for CE reads"
                raise RuntimeError(msg)
            self._pool_wrapper = wrapper
        pool = wrapper.get_pool()
        if pool is None:
            msg = "Shared PostgreSQL pool is not open"
            raise RuntimeError(msg)
        return pool

    async def save_dag(self, dag: GoalStepDAG) -> None:
        """Persist a GoalStepDAG via the shared loop persistence writer."""
        writer = await self._ensure_loop_writer()
        try:
            await writer.submit_save_ce_dag(self._loop_id, dag)
        except Exception:
            logger.warning("[CE] Failed to save DAG via persistence writer", exc_info=True)
            raise

    async def load_dag(self) -> GoalStepDAG | None:
        """Load and restore a GoalStepDAG from PostgreSQL, or `None`."""
        try:
            pool = await self._shared_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(_SELECT_DAG_SQL, (self._loop_id,))
                    row = await cur.fetchone()
        except Exception:
            logger.warning("[CE] Failed to load DAG from PostgreSQL", exc_info=True)
            return None

        if row is None:
            return None

        try:
            data = row["dag_json"]
            if not isinstance(data, dict):
                data = json.loads(data)
            snapshot = GoalStepDAGSnapshot.model_validate(data)
            dag = GoalStepDAG()
            dag.restore_from_snapshot(snapshot)
            return dag
        except Exception:
            logger.warning("[CE] Failed to parse DAG snapshot", exc_info=True)
            return None

    async def save_ledger(self, messages: list[dict[str, Any]]) -> None:
        """Persist ledger messages via the shared loop persistence writer."""
        writer = await self._ensure_loop_writer()
        try:
            await writer.submit_save_ce_ledger(self._loop_id, messages)
        except Exception:
            logger.warning("[CE] Failed to save ledger via persistence writer", exc_info=True)
            raise

    async def load_ledger(self) -> list[dict[str, Any]]:
        """Load ledger messages from PostgreSQL.

        Raises:
            LedgerCorruptionError: When the stored row exists but its JSON
                cannot be parsed (sticky corruption must not read as
                "empty ledger"). Database unavailability still returns `[]`.
        """
        try:
            pool = await self._shared_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(_SELECT_LEDGER_SQL, (self._loop_id,))
                    row = await cur.fetchone()
        except Exception:
            logger.warning("[CE] Failed to load ledger from PostgreSQL", exc_info=True)
            return []

        if row is None:
            return []

        try:
            data = row["ledger_json"]
            if isinstance(data, list):
                return data
            return json.loads(data) if isinstance(data, str) else list(data)
        except Exception:
            logger.error(
                "[CE] Corrupt ledger JSON for loop %s — failing loudly instead "
                "of returning an empty ledger",
                self._loop_id,
            )
            raise LedgerCorruptionError(self._loop_id) from None

    async def clear(self) -> None:
        """Delete all DAG and ledger rows for this loop_id."""
        try:
            pool = await self._shared_pool()
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(_DELETE_DAG_SQL, (self._loop_id,))
                    await cur.execute(_DELETE_LEDGER_SQL, (self._loop_id,))
        except Exception:
            logger.warning("[CE] Failed to clear CE tables in PostgreSQL", exc_info=True)

    async def close(self) -> None:
        """No per-loop pool; shared resources are daemon-scoped."""
