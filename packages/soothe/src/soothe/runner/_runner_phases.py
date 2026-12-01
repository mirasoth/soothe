"""Phase orchestration mixin for SootheRunner (LangGraph checkpointer helpers)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from soothe_nano.core.exceptions import ConfigurationError

logger = logging.getLogger(__name__)


def _create_host_serde() -> Any:
    """Checkpoint serde extended with host/routing types that ride in loop state.

    Every host enum written into loop state must be listed: an unlisted type is
    serialized but blocked on deserialize, which silently drops the value on
    restore (`Blocked deserialization of ... - not in allowed_msgpack_modules`).
    """
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from soothe_nano.protocols.routing import RoutingClassification, TaskComplexity
    from soothe_nano.utils.serde import create_soothe_serde

    serde: JsonPlusSerializer = create_soothe_serde().with_msgpack_allowlist(
        [
            RoutingClassification,
            TaskComplexity,
        ]
    )
    return serde


class PhasesMixin:
    """LangGraph checkpointer initialization.

    Mixed into `SootheRunner` -- all `self.*` attributes are defined
    on the concrete class.
    """

    # -- LangGraph stream with interrupt auto-resume -------------------------

    async def _ensure_checkpointer_initialized(self) -> None:
        """Attach the async checkpointer (RuntimeSqliteSaver / AsyncPostgresSaver).

        Created from `self._checkpointer_pool` and wired onto
        `self._core_agent.graph`. Prefer `_materialize_core_agent()` from
        StrangeLoop / autopilot entry points so LazyCoreAgent is compiled first;
        this method is also the LazyCoreAgent `materialize_hook`.

        In SQLite mode the checkpointer is a ``RuntimeSqliteSaver`` that
        routes all reads/writes through the process-scoped
        ``SqliteStoreRuntime`` (serialized writer, ``busy_timeout=60s``),
        sharing the same connection as the StrangeLoop state manager,
        heartbeat, and Context Engine.

        Raises:
            ConfigurationError: Checkpointer initialization failed.
        """
        from soothe.coreagent.lazy import LazyCoreAgent

        if isinstance(self._core_agent, LazyCoreAgent) and not self._core_agent.is_materialized:
            # Materialize so the async hook can attach the checkpointer. A silent
            # return here previously left interactive StrangeLoop graphs without
            # durable ``interrupt()`` state.
            await self._core_agent.amaterialize()
            return

        if self._checkpointer_initialized or self._checkpointer_pool is None:
            return

        agent = (
            self._core_agent.materialize()
            if isinstance(self._core_agent, LazyCoreAgent)
            else self._core_agent
        )

        # Check if agent supports LangGraph checkpointer (has .graph property)
        try:
            _ = agent.graph
        except NotImplementedError:
            # Agent doesn't use LangGraph checkpointer
            logger.debug("Agent does not support LangGraph checkpointer, skipping initialization")
            self._checkpointer_initialized = True
            return

        try:
            # Check if pool is a string (SQLite path) or an object (PostgreSQL pool)
            is_sqlite = isinstance(self._checkpointer_pool, str)
        except Exception:
            is_sqlite = False

        try:
            if is_sqlite:
                await self._init_sqlite_checkpointer_with_retry()
            else:
                # PostgreSQL: wrap initialization with retry for DB restart resilience
                await self._init_postgres_checkpointer_with_retry()
        except ModuleNotFoundError as exc:
            logger.error("Missing dependency for checkpointer: %s", exc)
            missing = str(exc.name) if exc.name else "unknown"
            raise ConfigurationError(
                f"Checkpointer initialization failed: missing module '{missing}'.\n"
                f"Install the required package and restart.\n"
                f"Persistent storage required - no fallback available."
            ) from exc
        except Exception as exc:
            logger.error("Failed to initialize async checkpointer: %s", exc)
            raise ConfigurationError(
                f"Checkpointer initialization failed: {exc}\n"
                f"Persistent storage required - no fallback available."
            )

    async def _init_sqlite_checkpointer_with_retry(
        self,
        max_attempts: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 4.0,
    ) -> None:
        """Initialize SQLite checkpointer backed by ``SqliteStoreRuntime``.

        Acquires a Runtime from ``SqliteRuntimeRegistry`` for the checkpoint
        database path, then wraps it in ``RuntimeSqliteSaver`` so all LangGraph
        checkpoint writes share the same serialized writer connection as the
        StrangeLoop state manager, heartbeat, and Context Engine. This
        eliminates the cross-connection lock race that occurred when
        ``AsyncSqliteSaver`` opened its own ``aiosqlite`` connection with
        sqlite3's default 5-second timeout.

        Ensures the parent directory exists before connecting (defensive
        against cleanup races and worker-subprocess directory absence),
        wraps ``SqliteRuntimeRegistry.acquire`` + ``RuntimeSqliteSaver.setup``
        in a try/except that releases the registry refcount on failure
        (prevents leaked Runtime references), and retries transient SQLite
        errors (WAL contention, file-lock races) with exponential backoff.

        Args:
            max_attempts: Maximum retry attempts (default: 3).
            base_delay: Initial retry delay in seconds (default: 1.0).
            max_delay: Maximum retry delay cap in seconds (default: 4.0).

        Raises:
            ConfigurationError if all retries exhausted or error is unrecoverable.
        """

        from soothe_nano.config.models import SqliteRuntimeConfig
        from soothe_nano.persistence.sqlite_runtime import SqliteRuntimeRegistry

        from soothe.sloop.checkpoints.retry_utils import is_recoverable_sqlite_error
        from soothe.sloop.checkpoints.runtime_checkpointer import RuntimeSqliteSaver

        db_path = Path(self._checkpointer_pool)
        delay = base_delay
        for attempt in range(1, max_attempts + 1):
            db_path.parent.mkdir(parents=True, exist_ok=True)

            runtime_acquired = False
            try:
                runtime = SqliteRuntimeRegistry.acquire(db_path, SqliteRuntimeConfig())
                runtime_acquired = True
                checkpointer = RuntimeSqliteSaver(
                    runtime,
                    db_path,
                    serde=_create_host_serde(),
                )
                await checkpointer.setup()

                self._checkpointer = checkpointer
                self._materialized_core_agent().graph.checkpointer = checkpointer
                self._checkpointer_initialized = True
                logger.info(
                    "RuntimeSqliteSaver created and tables initialized at %s",
                    db_path,
                )
                return
            except Exception as exc:
                # Release the registry refcount if the runtime was acquired
                # but setup failed, preventing a leaked Runtime reference.
                if runtime_acquired:
                    try:
                        await SqliteRuntimeRegistry.release(db_path)
                    except Exception:
                        logger.debug(
                            "Failed to release SqliteRuntimeRegistry after error",
                            exc_info=True,
                        )

                if not is_recoverable_sqlite_error(exc):
                    logger.error(
                        "[checkpointer_init] Unrecoverable SQLite error: %s: %s",
                        type(exc).__name__,
                        exc,
                    )
                    raise

                if attempt >= max_attempts:
                    logger.error(
                        "[checkpointer_init] All %d SQLite retries exhausted, last error: %s: %s",
                        max_attempts,
                        type(exc).__name__,
                        exc,
                    )
                    raise

                logger.warning(
                    "[checkpointer_init] Recoverable SQLite error on attempt %d/%d: %s. "
                    "Retrying in %.1fs...",
                    attempt,
                    max_attempts,
                    type(exc).__name__,
                    delay,
                )

                await asyncio.sleep(delay)
                delay = min(delay * 2, max_delay)

        # Should never reach here
        raise RuntimeError("Unexpected retry loop exit for SQLite checkpointer initialization")

    async def _init_postgres_checkpointer_with_retry(
        self,
        max_attempts: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 8.0,
    ) -> None:
        """Initialize PostgreSQL checkpointer with connection retry.

        Wraps pool.open() and checkpointer.setup() with exponential backoff
        retry for transient connection errors (AdminShutdown, server restart).

        Args:
            max_attempts: Maximum retry attempts (default: 3).
            base_delay: Initial retry delay in seconds (default: 1.0).
            max_delay: Maximum retry delay cap (default: 8.0).

        Raises:
            ConfigurationError if all retries exhausted.
        """
        from soothe.runner.resolver.shared_checkpointer_pool import SharedCheckpointerPool
        from soothe.sloop.checkpoints.retry_utils import ConnectionRetry

        delay = base_delay
        for attempt in range(1, max_attempts + 1):
            try:
                await self._checkpointer_pool.open()

                from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

                checkpointer = AsyncPostgresSaver(
                    self._checkpointer_pool, serde=_create_host_serde()
                )
                if SharedCheckpointerPool.is_shared_pool(self._checkpointer_pool):
                    await SharedCheckpointerPool.setup_checkpointer(
                        self._checkpointer_pool,
                        checkpointer.setup,
                    )
                else:
                    await checkpointer.setup()

                self._checkpointer = checkpointer
                self._materialized_core_agent().graph.checkpointer = checkpointer
                self._checkpointer_initialized = True
                logger.info(
                    "AsyncPostgresSaver pool open and tables initialized, checkpointer replaced"
                )
                return
            except Exception as exc:
                # Check if this is a recoverable connection error
                if not ConnectionRetry.is_recoverable_connection_error(exc):
                    logger.error(
                        "[checkpointer_init] Unrecoverable error: %s: %s",
                        type(exc).__name__,
                        exc,
                    )
                    raise

                # Last attempt - no more retries
                if attempt >= max_attempts:
                    logger.error(
                        "[checkpointer_init] All %d retries exhausted, last error: %s: %s",
                        max_attempts,
                        type(exc).__name__,
                        exc,
                    )
                    raise

                # Log retry and reset pool
                logger.warning(
                    "[checkpointer_init] Recoverable connection error on attempt %d/%d: %s. "
                    "Resetting pool and retrying in %.1fs...",
                    attempt,
                    max_attempts,
                    type(exc).__name__,
                    delay,
                )

                # Reset shared pool to force fresh connections
                if SharedCheckpointerPool.is_shared_pool(self._checkpointer_pool):
                    self._checkpointer_pool = await SharedCheckpointerPool.reset_shared_instance(
                        self._config
                    )
                    if self._checkpointer_pool is None:
                        raise RuntimeError(
                            "Failed to recreate shared checkpointer pool after reset"
                        )

                # Exponential backoff with cap
                await asyncio.sleep(delay)
                delay = min(delay * 2, max_delay)

        # Should never reach here
        raise RuntimeError("Unexpected retry loop exit for checkpointer initialization")
