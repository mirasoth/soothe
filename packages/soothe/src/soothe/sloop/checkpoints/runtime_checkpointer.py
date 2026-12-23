"""LangGraph checkpointer backed by the process-scoped ``SqliteStoreRuntime``.

All checkpoint reads and writes go through the same serialized writer
connection (``_writer_lock`` + ``BEGIN IMMEDIATE`` + ``busy_timeout=60s``)
that ``SQLitePersistenceBackend``, ``SqliteContextPersistence``, and the
StrangeLoop heartbeat use.  This eliminates the cross-connection lock
race that occurred when LangGraph's ``AsyncSqliteSaver`` opened its own
``aiosqlite`` connection with sqlite3's default 5-second timeout and no
coordination with the runtime writer.

The class implements the full ``BaseCheckpointSaver`` async + sync
interface.  Sync methods bridge to async via ``run_coroutine_threadsafe``
(same pattern as ``AsyncSqliteSaver``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
import threading
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    DeltaChannelHistory,
    SerializerProtocol,
    get_checkpoint_id,
    get_checkpoint_metadata,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite._delta import (
    DELTA_STAGE1_SQL,
    build_delta_channels_writes_history,
    build_delta_stage2_sql,
    step_walk_with_row,
)
from langgraph.checkpoint.sqlite.utils import search_where
from soothe_nano.persistence.sqlite_runtime import (  # type: ignore[import-untyped]
    SqliteRuntimeRegistry,
    SqliteStoreRuntime,
)

logger = logging.getLogger(__name__)

# Db paths whose checkpoint/writes DDL has run in this process. Worker pools
# mint one saver per agent against a shared db file; only the first runs DDL.
_DDL_INITIALIZED_PATHS: set[Path] = set()


class RuntimeSqliteSaver(BaseCheckpointSaver[str]):
    """Checkpoint saver that routes all DB I/O through ``SqliteStoreRuntime``.

    Acquires a Runtime from ``SqliteRuntimeRegistry`` for the given
    ``db_path`` — the same singleton that every other SQLite writer in the
    process uses.  Writes are serialized by the Runtime's ``_writer_lock``
    with ``busy_timeout=60s``; reads use the Runtime's reader pool.

    This class replaces ``AsyncSqliteSaver`` in the SQLite codepath,
    eliminating the uncoordinated ``aiosqlite.connect`` that caused
    ``OperationalError: database is locked`` under concurrent goals.

    Attributes:
        runtime: The ``SqliteStoreRuntime`` acquired from the registry.
        db_path: Resolved database path (for release on close).
        loop: The asyncio event loop (for sync→async bridge methods).
        is_setup: Whether ``setup()`` has run the DDL.
    """

    is_setup: bool

    def __init__(
        self,
        runtime: SqliteStoreRuntime,
        db_path: Path,
        *,
        serde: SerializerProtocol | None = None,
    ) -> None:
        super().__init__(serde=serde)
        self.jsonplus_serde = JsonPlusSerializer()
        self.runtime = runtime
        self.db_path = db_path
        self.loop = asyncio.get_running_loop()
        self.is_setup = False
        self._setup_lock = threading.Lock()

    # ------------------------------------------------------------------
    # setup
    # ------------------------------------------------------------------

    async def setup(self) -> None:
        """Create the ``checkpoints`` and ``writes`` tables if absent.

        DDL is idempotent (``CREATE TABLE IF NOT EXISTS``) and runs through
        the Runtime writer so it participates in write serialization.  The
        Runtime already sets ``PRAGMA journal_mode=WAL`` and
        ``PRAGMA foreign_keys=ON`` on every connection, so those pragmas are
        not re-issued here. Worker pools mint one saver per agent against the
        same db path; the class-level set skips the DDL round-trip for every
        saver after the first in this process.
        """
        with self._setup_lock:
            if self.is_setup:
                return
            if self.db_path in _DDL_INITIALIZED_PATHS:
                self.is_setup = True
                return

            def _ddl(conn: Any) -> None:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS checkpoints (
                        thread_id TEXT NOT NULL,
                        checkpoint_ns TEXT NOT NULL DEFAULT '',
                        checkpoint_id TEXT NOT NULL,
                        parent_checkpoint_id TEXT,
                        type TEXT,
                        checkpoint BLOB,
                        metadata BLOB,
                        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS writes (
                        thread_id TEXT NOT NULL,
                        checkpoint_ns TEXT NOT NULL DEFAULT '',
                        checkpoint_id TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        idx INTEGER NOT NULL,
                        channel TEXT NOT NULL,
                        type TEXT,
                        value BLOB,
                        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
                    )
                    """
                )

            await self.runtime.run_write(_ddl)
            self.is_setup = True
            _DDL_INITIALIZED_PATHS.add(self.db_path)

    # ------------------------------------------------------------------
    # async write methods
    # ------------------------------------------------------------------

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        """Save a checkpoint row."""
        await self.setup()
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"]["checkpoint_ns"]
        type_, serialized_checkpoint = self.serde.dumps_typed(checkpoint)
        serialized_metadata = json.dumps(
            get_checkpoint_metadata(config, metadata), ensure_ascii=False
        ).encode("utf-8", "ignore")

        def _write(conn: sqlite3.Connection) -> RunnableConfig:
            conn.execute(
                "INSERT OR REPLACE INTO checkpoints "
                "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, "
                "type, checkpoint, metadata) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(config["configurable"]["thread_id"]),
                    checkpoint_ns,
                    checkpoint["id"],
                    config["configurable"].get("checkpoint_id"),
                    type_,
                    serialized_checkpoint,
                    serialized_metadata,
                ),
            )
            return {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": checkpoint["id"],
                }
            }

        return cast(RunnableConfig, await self.runtime.run_write(_write))

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """Store intermediate writes linked to a checkpoint."""
        query = (
            "INSERT OR REPLACE INTO writes "
            "(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            if all(w[0] in WRITES_IDX_MAP for w in writes)
            else "INSERT OR IGNORE INTO writes "
            "(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        )
        await self.setup()

        rows = [
            (
                str(config["configurable"]["thread_id"]),
                str(config["configurable"]["checkpoint_ns"]),
                str(config["configurable"]["checkpoint_id"]),
                task_id,
                WRITES_IDX_MAP.get(channel, idx),
                channel,
                *self.serde.dumps_typed(value),
            )
            for idx, (channel, value) in enumerate(writes)
        ]

        def _write(conn: sqlite3.Connection) -> None:
            conn.executemany(query, rows)

        await self.runtime.run_write(_write)

    async def adelete_thread(self, thread_id: str) -> None:
        """Delete all checkpoints and writes for ``thread_id``."""

        def _write(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM checkpoints WHERE thread_id = ?", (str(thread_id),))
            conn.execute("DELETE FROM writes WHERE thread_id = ?", (str(thread_id),))

        await self.runtime.run_write(_write)

    # ------------------------------------------------------------------
    # async read methods
    # ------------------------------------------------------------------

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        """Retrieve a checkpoint tuple (checkpoint + pending writes)."""
        await self.setup()
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")

        def _read(conn: sqlite3.Connection) -> tuple | None:
            if checkpoint_id := get_checkpoint_id(config):
                cur = conn.execute(
                    "SELECT thread_id, checkpoint_id, parent_checkpoint_id, "
                    "type, checkpoint, metadata FROM checkpoints "
                    "WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ?",
                    (
                        str(config["configurable"]["thread_id"]),
                        checkpoint_ns,
                        checkpoint_id,
                    ),
                )
            else:
                cur = conn.execute(
                    "SELECT thread_id, checkpoint_id, parent_checkpoint_id, "
                    "type, checkpoint, metadata FROM checkpoints "
                    "WHERE thread_id = ? AND checkpoint_ns = ? "
                    "ORDER BY checkpoint_id DESC LIMIT 1",
                    (str(config["configurable"]["thread_id"]), checkpoint_ns),
                )
            return cast(tuple | None, cur.fetchone())

        value = await self.runtime.run_read(_read)
        if value is None:
            return None

        (
            thread_id,
            checkpoint_id,
            parent_checkpoint_id,
            type_tag,
            checkpoint_blob,
            metadata_blob,
        ) = value

        resolved_config: RunnableConfig = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }

        def _read_writes(conn: sqlite3.Connection) -> list[tuple]:
            cur = conn.execute(
                "SELECT task_id, channel, type, value FROM writes "
                "WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ? "
                "ORDER BY task_id, idx",
                (thread_id, checkpoint_ns, checkpoint_id),
            )
            return cast(list[tuple], cur.fetchall())

        write_rows = await self.runtime.run_read(_read_writes)

        return CheckpointTuple(
            resolved_config,
            self.serde.loads_typed((type_tag, checkpoint_blob)),
            _loads_metadata(metadata_blob),
            (
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": parent_checkpoint_id,
                    }
                }
                if parent_checkpoint_id
                else None
            ),
            [
                (task_id, channel, self.serde.loads_typed((wtype, wvalue)))
                for task_id, channel, wtype, wvalue in write_rows
            ],
        )

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        """List checkpoints matching criteria (newest first)."""
        await self.setup()
        where, params = search_where(config, filter, before)
        query = (
            f"SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, "
            f"type, checkpoint, metadata FROM checkpoints {where} "
            f"ORDER BY checkpoint_id DESC"
        )
        if limit is not None:
            query += " LIMIT ?"
            params = (*params, limit)

        def _read_checkpoints(conn: sqlite3.Connection) -> list[tuple]:
            cur = conn.execute(query, params)
            return cast(list[tuple], cur.fetchall())

        rows = await self.runtime.run_read(_read_checkpoints)

        for (
            thread_id,
            checkpoint_ns,
            checkpoint_id,
            parent_checkpoint_id,
            type_tag,
            checkpoint_blob,
            metadata_blob,
        ) in rows:

            def _read_writes(
                conn: sqlite3.Connection,
                _tid: str = thread_id,
                _ns: str = checkpoint_ns,
                _cid: str = checkpoint_id,
            ) -> list[tuple]:
                cur = conn.execute(
                    "SELECT task_id, channel, type, value FROM writes "
                    "WHERE thread_id = ? AND checkpoint_ns = ? AND checkpoint_id = ? "
                    "ORDER BY task_id, idx",
                    (_tid, _ns, _cid),
                )
                return cast(list[tuple], cur.fetchall())

            write_rows = await self.runtime.run_read(_read_writes)

            yield CheckpointTuple(
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": checkpoint_id,
                    }
                },
                self.serde.loads_typed((type_tag, checkpoint_blob)),
                _loads_metadata(metadata_blob),
                (
                    {
                        "configurable": {
                            "thread_id": thread_id,
                            "checkpoint_ns": checkpoint_ns,
                            "checkpoint_id": parent_checkpoint_id,
                        }
                    }
                    if parent_checkpoint_id
                    else None
                ),
                [
                    (task_id, channel, self.serde.loads_typed((wtype, wvalue)))
                    for task_id, channel, wtype, wvalue in write_rows
                ],
            )

    # ------------------------------------------------------------------
    # delta channel history
    # ------------------------------------------------------------------

    async def aget_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, DeltaChannelHistory]:
        """Fast-path delta channel history via direct storage access.

        Mirrors ``AsyncSqliteSaver.aget_delta_channel_history`` but runs
        synchronously through the Runtime reader pool.
        """
        if not channels:
            return {}
        channels = list(channels)
        await self.setup()
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        checkpoint_id = get_checkpoint_id(config)
        if checkpoint_id is None:
            target = await self.aget_tuple(config)
            if target is None:
                return {ch: {"writes": []} for ch in channels}
            checkpoint_id = target.config["configurable"]["checkpoint_id"]

        target_cid = checkpoint_id

        def _read_delta(conn: sqlite3.Connection) -> dict[str, DeltaChannelHistory]:
            chain_by_ch: dict[str, list[str]] = {ch: [] for ch in channels}
            seed_val_by_ch: dict[str, Any] = {}
            walk_state: dict[str, Any] = {}
            seeded: set[str] = set()

            cur = conn.execute(DELTA_STAGE1_SQL, (thread_id, checkpoint_ns, target_cid))
            for row in cur:
                cid, parent_cid, type_tag, blob = row
                if step_walk_with_row(
                    cid=cid,
                    parent_cid=parent_cid,
                    type_tag=type_tag,
                    blob=blob,
                    target_id=target_cid,
                    serde=self.serde,
                    chain_by_ch=chain_by_ch,
                    seed_val_by_ch=seed_val_by_ch,
                    walk_state=walk_state,
                    seeded=seeded,
                    channels=channels,
                ):
                    break

            channels_with_chain = [ch for ch in channels if chain_by_ch[ch]]
            stage2_sql = build_delta_stage2_sql(
                chain_lens=[len(chain_by_ch[ch]) for ch in channels_with_chain],
            )
            if stage2_sql:
                stage2_params: list[Any] = []
                for ch in channels_with_chain:
                    stage2_params.extend([thread_id, checkpoint_ns, ch, *chain_by_ch[ch]])
                s2_cur = conn.execute(stage2_sql, stage2_params)
                stage2_rows = s2_cur.fetchall()
            else:
                stage2_rows = []

            return cast(
                dict[str, DeltaChannelHistory],
                build_delta_channels_writes_history(
                    channels=channels,
                    chain_by_ch=chain_by_ch,
                    seed_val_by_ch=seed_val_by_ch,
                    seeded=seeded,
                    stage2_rows=stage2_rows,
                    serde=self.serde,
                ),
            )

        return cast(Mapping[str, DeltaChannelHistory], await self.runtime.run_read(_read_delta))

    # ------------------------------------------------------------------
    # sync bridge methods (called from non-async threads)
    # ------------------------------------------------------------------

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        """Sync bridge to ``aget_tuple``."""
        return asyncio.run_coroutine_threadsafe(  # type: ignore[arg-type]
            self.aget_tuple(config), self.loop
        ).result()

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        """Sync bridge to ``alist``."""
        aiter_ = self.alist(config, filter=filter, before=before, limit=limit)
        while True:
            try:
                yield asyncio.run_coroutine_threadsafe(anext(aiter_), self.loop).result()  # type: ignore[arg-type]
            except StopAsyncIteration:
                break

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        """Sync bridge to ``aput``."""
        return asyncio.run_coroutine_threadsafe(
            self.aput(config, checkpoint, metadata, new_versions), self.loop
        ).result()

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """Sync bridge to ``aput_writes``."""
        asyncio.run_coroutine_threadsafe(
            self.aput_writes(config, writes, task_id, task_path), self.loop
        ).result()

    def delete_thread(self, thread_id: str) -> None:
        """Sync bridge to ``adelete_thread``."""
        asyncio.run_coroutine_threadsafe(self.adelete_thread(thread_id), self.loop).result()

    def get_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, DeltaChannelHistory]:
        """Sync bridge to ``aget_delta_channel_history``."""
        return asyncio.run_coroutine_threadsafe(
            self.aget_delta_channel_history(config=config, channels=channels),
            self.loop,
        ).result()

    # ------------------------------------------------------------------
    # version + close
    # ------------------------------------------------------------------

    def get_next_version(self, current: str | None, channel: None) -> str:
        """Generate the next monotonically increasing version ID."""
        if current is None:
            current_v = 0
        elif isinstance(current, int):
            current_v = current
        else:
            current_v = int(current.split(".")[0])
        next_v = current_v + 1
        next_h = random.random()
        return f"{next_v:032}.{next_h:016}"

    async def aclose(self) -> None:
        """Release the ``SqliteRuntimeRegistry`` refcount for this db_path.

        Does not close the underlying Runtime if other components
        (``SQLitePersistenceBackend``, etc.) still hold references —
        the registry refcount handles that.
        """
        await SqliteRuntimeRegistry.release(self.db_path)
        logger.info("RuntimeSqliteSaver released registry refcount path=%s", self.db_path)


def _loads_metadata(blob: bytes | None) -> CheckpointMetadata:
    """Deserialize metadata blob, returning ``{}`` when ``None``."""
    if blob is None:
        return {}
    return cast(CheckpointMetadata, json.loads(blob))


__all__ = ["RuntimeSqliteSaver"]
