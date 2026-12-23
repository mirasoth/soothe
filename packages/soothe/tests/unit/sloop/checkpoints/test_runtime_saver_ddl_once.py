"""RuntimeSqliteSaver DDL runs once per db path per process.

Worker pools mint one saver per agent against the same checkpoints.db; every
saver re-ran the CREATE TABLE DDL through the serialized writer. Only the
first saver for a path in this process may run it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from soothe.sloop.checkpoints.runtime_checkpointer import (
    _DDL_INITIALIZED_PATHS,
    RuntimeSqliteSaver,
)


@pytest.fixture(autouse=True)
def _clean_ddl_cache() -> None:
    _DDL_INITIALIZED_PATHS.clear()
    yield
    _DDL_INITIALIZED_PATHS.clear()


async def test_setup_ddl_runs_once_per_path(tmp_path: Path) -> None:
    from soothe_nano.config.models import SqliteRuntimeConfig
    from soothe_nano.persistence.sqlite_runtime import SqliteRuntimeRegistry

    db_path = tmp_path / "checkpoints.db"
    try:
        first = RuntimeSqliteSaver(
            SqliteRuntimeRegistry.acquire(db_path, SqliteRuntimeConfig()), db_path
        )
        await first.setup()
        assert first.is_setup
        assert db_path in _DDL_INITIALIZED_PATHS

        second = RuntimeSqliteSaver(
            SqliteRuntimeRegistry.acquire(db_path, SqliteRuntimeConfig()), db_path
        )
        # Replace run_write with a sentinel: the DDL must not run again.
        second.runtime.run_write = _fail_write  # type: ignore[method-assign]
        await second.setup()
        assert second.is_setup
    finally:
        await SqliteRuntimeRegistry.release(db_path)


async def _fail_write(*_a: object, **_k: object) -> None:
    raise AssertionError("DDL must not run twice for the same db path")
