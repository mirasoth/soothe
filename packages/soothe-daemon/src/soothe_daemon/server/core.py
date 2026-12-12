"""Soothe daemon server - background agent runner with WebSocket IPC."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import threading
from collections.abc import Callable
from typing import Any

from soothe.config import SootheConfig
from soothe.config.reload import ConfigReloadEvent, ConfigWatcher
from soothe.logging import ThreadAuditLogger
from soothe.sloop.checkpoints.manager import (
    StrangeLoopCheckpointPersistenceManager,
)
from soothe.workspace import (
    cleanup_anonymous_workspaces,
    resolve_daemon_workspace,
)

from soothe_daemon.bootstrap.logging import set_client_id
from soothe_daemon.bootstrap.paths import pid_path
from soothe_daemon.bootstrap.singleton import (
    acquire_pid_lock,
    cleanup_pid,
    release_pid_lock,
)
from soothe_daemon.channel_manager import ChannelManager
from soothe_daemon.config import SootheDaemonConfig
from soothe_daemon.event import EventBus, EventSizeDistributionCollector, loop_event_topic
from soothe_daemon.protocol import MessageRouter
from soothe_daemon.query import QueryEngine
from soothe_daemon.runtime.loop_dispatcher import LoopInputDispatcher
from soothe_daemon.runtime.thread_state import ThreadStateRegistry
from soothe_daemon.runtime.tracked_tasks import TrackedTaskRegistry
from soothe_daemon.server.auth_handler import AuthHandler
from soothe_daemon.server.handlers import DaemonHandlersMixin
from soothe_daemon.server.session import ClientSessionManager
from soothe_daemon.services.memory_profiler import MemoryProfiler

logger = logging.getLogger(__name__)

_CLEANUP_TIMEOUT_S = 3.0
_STOP_TIMEOUT_S = 8.0
_HEARTBEAT_INTERVAL_S = 5.0  # Broadcast heartbeat every 5 seconds
_TASK_DRAIN_TIMEOUT_S = 5.0  # Bound on awaiting cancelled background tasks


def _log_startup_banner(channel_manager: ChannelManager | None) -> None:
    """Log a clean startup banner with channel info."""
    from soothe_daemon import __version__

    # Get channel details
    channels = channel_manager.get_channel_info() if channel_manager else []
    if channels:
        channel_str = " | ".join(f"{c['type']}: {c['client_count']} clients" for c in channels)
    else:
        channel_str = "none"

    # Compact single-line banner
    logger.info(
        "╭─ Soothe v%s ── channels: %s ──╯",
        __version__,
        channel_str,
    )


class SootheDaemon(DaemonHandlersMixin):
    """Background daemon that runs `SootheRunner` and serves TUI clients."""

    def __init__(
        self,
        config: SootheConfig | None = None,
        daemon_config: SootheDaemonConfig | None = None,
        *,
        handle_sigint_shutdown: bool = True,
    ) -> None:
        """Initialize the Soothe daemon."""
        self._config = config or SootheConfig()
        self._daemon_config = daemon_config or SootheDaemonConfig()
        self._handle_sigint_shutdown = handle_sigint_shutdown

        # Host kill_process guards (pidfile + production WS port) — nano hook
        from soothe.security.daemon_kill_guards import ensure_daemon_kill_guards_installed

        ensure_daemon_kill_guards_installed(port=self._daemon_config.transports.websocket.port)

        # Shared persistence manager — PostgreSQL deferred until start() after pool pre-open
        self._persistence_manager: StrangeLoopCheckpointPersistenceManager | None = None
        if self._config.persistence.default_backend != "postgresql":
            self._persistence_manager = StrangeLoopCheckpointPersistenceManager(
                config=self._config,
                display_loop_purger=self._make_display_loop_purger(),
            )

        # Resolve daemon workspace (ephemeral TEMP unless SOOTHE_WORKSPACE set)
        self._daemon_workspace = resolve_daemon_workspace()
        logger.info("Daemon workspace: %s", self._daemon_workspace)

        # Incremental skill index (mtime-cached, global user skills only)
        from soothe_nano.skills.index import SkillIndex

        self._skill_index = SkillIndex()

        self._runner: Any = None
        self._cron_service: Any = None  # CronService | None (RFC-229)
        self._running = False
        self._started_at: str | None = None
        self._current_query_task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        max_queue_size = self._daemon_config.max_input_queue_size
        self._loop_input_dispatcher = LoopInputDispatcher(self, max_queue_size=max_queue_size)
        # Unified goal follow-on: parked user-confirmed handoffs keyed by
        # loop_id (populated by the durable follow_on_park dispatcher rows so
        # daemon restarts restore the registry via recover_pending_inputs).
        self._pending_follow_ons: dict[str, dict[str, Any]] = {}
        #: Every fire-and-forget daemon task spawned through
        #: :class:`TrackedTaskRegistry`, drained by ``_stop_internal``.
        self._tracked_tasks = TrackedTaskRegistry()
        self._cleanup_task: asyncio.Task[None] | None = None
        self._postgres_pool_task: asyncio.Task[None] | None = None
        self._inactivity_check_task: asyncio.Task[None] | None = None
        self._loop_gc_task: asyncio.Task[None] | None = None
        self._loop_status_reconciliation_task: asyncio.Task[None] | None = None
        self._stale_worker_reap_task: asyncio.Task[None] | None = None
        self._background_process_gc_task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._event_size_stats_task: asyncio.Task[None] | None = None
        self._event_bus_cleanup_task: asyncio.Task[None] | None = None  #
        # Smart heartbeat tracking
        self._last_broadcast_monotonic: float = 0.0
        # Message dispatch concurrency control
        self._dispatch_semaphore: asyncio.Semaphore = asyncio.Semaphore(
            self._daemon_config.max_concurrent_dispatches
        )
        self._dispatch_tasks: dict[str, set[asyncio.Task]] = {}  # client_id -> in-flight tasks
        self._thread_logger: ThreadAuditLogger | None = None
        self._pid_lock_fd: int | None = None
        # Channel manager for multi-channel support (RFC-620)
        self._channel_manager: ChannelManager | None = None
        # Event bus architecture (RFC-0013)
        self._event_size_stats: EventSizeDistributionCollector | None = None
        if self._daemon_config.event_size_stats_enabled:
            self._event_size_stats = EventSizeDistributionCollector()
        self._event_bus: EventBus = EventBus(event_size_stats=self._event_size_stats)
        self._session_manager: ClientSessionManager = ClientSessionManager(
            self._event_bus,
            cancel_callback=self._cancel_loop_for_session,
            dispatch_cleanup_callback=self._cleanup_dispatch_tasks,  #
            config=self._config,  # RFC-614: for streaming interval config
        )
        # Keys: LangGraph checkpoint id (``configurable.thread_id``), not ``loop_id``.
        self._active_threads: dict[str, asyncio.Task] = {}
        #: Loop ids for all in-flight streams (heartbeats; internal only).
        self._active_stream_loop_ids: set[str] = set()
        #: Loop ids with an admitted query (exclusive per loop; Phase 2.2).
        self._loops_with_active_query: set[str] = set()
        #: Loops queued/enqueued for auto-resume (reconciliation exemption).
        self._auto_resume_protected_loop_ids: set[str] = set()
        self._auto_resume_release_task: asyncio.Task[None] | None = None
        # Lock protecting query state transitions (_active_threads, _current_query_task)
        self._query_state_lock = asyncio.Lock()
        from soothe_daemon.runtime.loop_broadcast_budget import LoopBroadcastBudget

        self._loop_broadcast_budget = LoopBroadcastBudget(
            int(getattr(self._daemon_config, "max_in_flight_broadcasts_per_loop", 80) or 0)
        )
        # Daemon readiness state for explicit startup handshake (RFC-0023)
        self._readiness_state: str = "starting"
        self._readiness_message: str | None = None
        # Per-thread isolation: populated when runner exists
        self._thread_registry: ThreadStateRegistry = ThreadStateRegistry()
        # Global cross-thread input history
        self._global_history: Any = None  # GlobalInputHistory | None
        self._query_engine: QueryEngine = QueryEngine(self)
        self._message_router: MessageRouter = MessageRouter(self)
        # MCP registry (RFC-412): daemon-singleton for MCP connections
        self._mcp_registry: Any = None  # MCPRegistry | None
        # Per-loop display card ledger (RFC-413).
        from soothe_daemon.display import LoopCardManager

        self._card_manager: LoopCardManager = LoopCardManager(
            self,
            ingest_queue_maxsize=int(
                getattr(self._daemon_config, "card_ingest_queue_maxsize", 2000) or 2000
            ),
            flush_debounce_ms=int(
                getattr(self._daemon_config, "card_flush_debounce_ms", 200) or 200
            ),
        )
        # Memory profiler (tracemalloc) for leak detection
        self._memory_profiler: MemoryProfiler | None = None
        if self._daemon_config.memory_profiling.enabled:
            self._memory_profiler = MemoryProfiler(self._daemon_config.memory_profiling)

        # RFC-307: Identity service (AKSK auth + JWT tokens)
        self._identity_service: Any | None = None  # IdentityService | None
        self._auth_handler: AuthHandler | None = None
        if self._daemon_config.identity.enabled:
            self._identity_service = self._create_identity_service()
            self._auth_handler = AuthHandler(self._identity_service)
            logger.info("[Identity] Service enabled")

        # Config hot-reload support (FMR-04)
        self._config_lock = threading.RLock()  # Protects _config and _daemon_config swaps
        self._config_watcher: ConfigWatcher | None = None
        self._config_reload_enabled = False

    def _create_identity_service(self) -> Any:
        """Create IdentityService from daemon identity config.

        Returns:
            IdentityService instance configured with JWT key and SQLite backend.

        Raises:
            RuntimeError: If JWT signing key is required but not available.
        """

        from soothe.identity.identity_service import IdentityService

        identity_cfg = self._daemon_config.identity

        # Resolve JWT signing key (env var takes priority)
        jwt_key = identity_cfg.tokens.jwt_signing_key
        if not jwt_key:
            jwt_key = os.environ.get("SOOTHE_JWT_KEY", "")
        if not jwt_key:
            import secrets

            jwt_key = secrets.token_urlsafe(32)
            logger.warning(
                "[Identity] JWT signing key not configured — auto-generated "
                "(tokens will not survive daemon restart). Set SOOTHE_JWT_KEY env var "
                "or identity.tokens.jwt_signing_key in config for persistence."
            )

        # Use shared data directory for identity database (sqlite mode),
        # or soothe_metadata when persistence.default_backend=postgresql.
        if self._config.persistence.default_backend == "postgresql":
            return IdentityService(
                jwt_key=jwt_key,
                access_expiry_hours=identity_cfg.tokens.access_token_expiry_hours,
                refresh_expiry_days=identity_cfg.tokens.refresh_token_expiry_days,
                default_aksk_expiry_days=identity_cfg.aksk.default_expiry_days,
                max_aksk_expiry_days=identity_cfg.aksk.max_expiry_days,
                enabled=True,
                postgres_dsn=self._config.resolve_postgres_dsn_for_database("metadata"),
            )

        from soothe_nano.paths import resolve_identity_db_path

        db_path = resolve_identity_db_path()
        return IdentityService(
            db_path=db_path,
            jwt_key=jwt_key,
            access_expiry_hours=identity_cfg.tokens.access_token_expiry_hours,
            refresh_expiry_days=identity_cfg.tokens.refresh_token_expiry_days,
            default_aksk_expiry_days=identity_cfg.aksk.default_expiry_days,
            max_aksk_expiry_days=identity_cfg.aksk.max_expiry_days,
            enabled=True,
        )

    def _build_identity_runtime(self) -> Any | None:
        """Build identity runtime bundle for agent/runner injection.

        Returns:
            IdentityRuntime when identity service is enabled, else None.
        """
        if self._identity_service is None:
            return None

        from soothe.identity.runtime import IdentityRuntime

        return IdentityRuntime(
            service=self._identity_service,
            config=self._daemon_config.identity,
            thread_context=self._thread_registry,
        )

    def _make_display_loop_purger(self) -> Callable[[str], None]:
        """Build a purge callable backed by the daemon display card store.

        Injected into `StrangeLoopCheckpointPersistenceManager` so the host can
        purge a loop's display rows without importing the daemon (PR-2).
        """
        from soothe_daemon.display.display_store import get_display_card_store

        def _purge_display_loop(loop_id: str) -> None:
            get_display_card_store().delete_loop(loop_id)

        return _purge_display_loop

    def _on_sighup_reload(self) -> None:
        """Handle SIGHUP signal for config reload."""
        logger.info("Received SIGHUP, triggering config reload")
        self.reload_config_now()

    # -- config hot-reload --------------------------------------------------

    def _on_config_reload(self, event: ConfigReloadEvent) -> None:
        """Handle config reload event from ConfigWatcher.

        Atomically swaps config instances and emits event on the bus.

        Args:
            event: Config reload event with old/new config and error info.
        """
        if event.error is not None:
            logger.error(
                "Config reload failed for %s: %s",
                event.config_type,
                event.error,
            )
            self._emit_config_reload_event(event)
            return

        with self._config_lock:
            if event.config_type == "agent":
                self._config = event.new_config
                logger.info("Agent config reloaded from %s", event.config_path)
            elif event.config_type == "daemon":
                self._daemon_config = event.new_config
                logger.info("Daemon config reloaded from %s", event.config_path)
            else:
                logger.warning("Unknown config type reloaded: %s", event.config_type)
                return

        self._emit_config_reload_event(event)

    def _emit_config_reload_event(self, event: ConfigReloadEvent) -> None:
        """Emit config reload event on the event bus for client notification.

        Args:
            event: Config reload event to emit.
        """
        import asyncio

        # Extract audit info if available
        audit_entry = event.audit_entry
        old_hash = audit_entry.old_config_hash if audit_entry else ""
        new_hash = audit_entry.new_config_hash if audit_entry else ""
        timestamp = audit_entry.timestamp if audit_entry else ""

        payload = {
            "type": "event",
            "event_type": "config_reload",
            "config_type": event.config_type,
            "config_path": str(event.config_path),
            "success": event.error is None,
            "error": str(event.error) if event.error else None,
            "old_config_hash": old_hash,
            "new_config_hash": new_hash,
            "timestamp": timestamp,
        }

        if self._event_bus is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.call_soon_threadsafe(
                    lambda: asyncio.ensure_future(
                        self._event_bus.publish("global", payload),
                    )
                )
            except RuntimeError:
                logger.debug("Could not emit config reload event: no running loop")

    def enable_config_reload(
        self,
        agent_config_path: str | None = None,
        daemon_config_path: str | None = None,
        validate_before_reload: bool = True,
    ) -> None:
        """Enable hot-reload for agent and/or daemon config files.

        Args:
            agent_config_path: Path to nano.yml (defaults to ~/.soothe/config/nano.yml).
            daemon_config_path: Path to daemon.yml (defaults to ~/.soothe/config/daemon.yml).
            validate_before_reload: Whether to validate config before swapping (default True).
            When True, the loaded config undergoes Pydantic validation before being swapped
            into the active config. If validation fails, the swap is skipped and an error
            is logged with ConfigReloadedEvent emitted with the error field.
        """
        from pathlib import Path

        from pydantic import BaseModel, ValidationError
        from soothe.config.reload import (
            DEFAULT_DAEMON_CONFIG_PATH,
            DEFAULT_NANO_CONFIG_PATH,
            _load_agent_config,
        )

        if self._config_watcher is not None:
            logger.warning("Config reload already enabled")
            return

        agent_path = Path(agent_config_path or DEFAULT_NANO_CONFIG_PATH)
        daemon_path = Path(daemon_config_path or DEFAULT_DAEMON_CONFIG_PATH)

        self._config_watcher = ConfigWatcher(debounce_seconds=1.0)

        # Create validators that perform Pydantic validation
        def _validate_pydantic_config(config: BaseModel) -> bool:
            """Validate a Pydantic config model before swap."""
            try:
                # Re-validate to catch any issues (loader already validates, but this is explicit)
                config.model_validate(config.model_dump())
                return True
            except ValidationError as e:
                logger.error("Config validation failed: %s", e)
                return False

        if agent_path.exists():
            self._config_watcher.watch_config(
                path=agent_path,
                config_type="agent",
                loader=lambda: _load_agent_config(agent_path),
                callback=self._on_config_reload,
                validator=_validate_pydantic_config if validate_before_reload else None,
            )
            soothe_sibling = agent_path.parent / "soothe.yml"
            if agent_path.name == "nano.yml" and soothe_sibling.exists():
                self._config_watcher.watch_config(
                    path=soothe_sibling,
                    config_type="agent",
                    loader=lambda: _load_agent_config(agent_path),
                    callback=self._on_config_reload,
                    validator=_validate_pydantic_config if validate_before_reload else None,
                )
        else:
            logger.debug("Agent config path does not exist, skipping watch: %s", agent_path)

        if daemon_path.exists():
            self._config_watcher.watch_config(
                path=daemon_path,
                config_type="daemon",
                loader=lambda: SootheDaemonConfig.from_yaml_file(str(daemon_path)),
                callback=self._on_config_reload,
                validator=_validate_pydantic_config if validate_before_reload else None,
            )
        else:
            logger.debug("Daemon config path does not exist, skipping watch: %s", daemon_path)

        self._config_watcher.start()
        self._config_reload_enabled = True
        logger.info(
            "Config hot-reload enabled (SIGHUP triggers reload, validation=%s)",
            validate_before_reload,
        )

    def disable_config_reload(self) -> None:
        """Disable hot-reload and stop the config watcher."""
        if self._config_watcher is None:
            return

        self._config_watcher.stop()
        self._config_watcher = None
        self._config_reload_enabled = False
        logger.info("Config hot-reload disabled")

    def reload_config_now(self) -> None:
        """Manually trigger immediate config reload (bypass debounce)."""
        if self._config_watcher is None:
            logger.warning("Config reload not enabled, cannot reload")
            return

        self._config_watcher.reload_now()

    async def _cancel_loop_for_session(self, loop_id: str) -> None:
        """Cancel in-flight work for a loop when a client disconnects."""
        if not str(loop_id or "").strip():
            logger.warning("[Session] cancel_callback with empty loop_id; ignoring")
            return
        qe = getattr(self, "_query_engine", None)
        if qe is not None:
            await qe.cancel_loop(loop_id)

    async def _cancel_cron_dispatched_loop(self, loop_id: str) -> bool:
        """Cancel the active turn of a cron-dispatched loop.

        Cron cancel propagation hook. Returns True when a turn is active or
        starting (the goal-boundary callback then finalizes the cancelling
        job once the turn ends); False when the loop is idle so the caller
        can finalize immediately.
        """
        lid = str(loop_id or "").strip()
        qe = getattr(self, "_query_engine", None)
        if qe is None or not lid:
            return False
        turn_active = (
            lid in self._loops_with_active_query
            or lid in getattr(qe, "_loops_turn_starting", set())
            or lid in getattr(qe, "_active_runners", {})
        )
        if not turn_active:
            return False
        await qe.cancel_loop(lid)
        return True

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        """Start the daemon server using the transport manager."""
        from concurrent.futures import ThreadPoolExecutor

        from soothe.runner import SootheRunner

        # Acquire singleton lock *before* heavy init
        self._pid_lock_fd = acquire_pid_lock()
        if self._pid_lock_fd is None:
            raise RuntimeError("Another Soothe daemon is already running (PID lock held)")

        self._readiness_state = "warming"
        self._readiness_message = None

        try:
            # Configure custom default executor for asyncio.to_thread() calls
            # This prevents "couldn't stop thread" errors on daemon shutdown
            loop = asyncio.get_running_loop()
            self._default_executor = ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="daemon-async"
            )
            loop.set_default_executor(self._default_executor)

            # RFC-221: env overrides are applied natively by pydantic-settings
            # (env_prefix="SOOTHE_DAEMON_" + env_nested_delimiter="__")

            if self._config.persistence.postgres_base_dsn:
                from soothe_nano.persistence.postgres_provisioning import (
                    PostgresProvisioning,
                )

                try:
                    await PostgresProvisioning.ensure_databases_async(self._config)
                except Exception:
                    self._readiness_state = "error"
                    self._readiness_message = "PostgreSQL database provisioning failed"
                    logger.exception("PostgreSQL database provisioning failed at daemon startup")
                    raise

            # Unified persistence: cron/identity follow default_backend via host
            # stores; the display card store is daemon-owned (PR-2).
            try:
                from soothe.persistence.unified import configure_unified_persistence

                configure_unified_persistence(self._config)
                if self._config.persistence.default_backend == "sqlite":
                    from soothe_nano.persistence.sqlite_runtime import SqliteRuntimeRegistry

                    SqliteRuntimeRegistry.set_default_config(self._config.persistence.sqlite)
            except Exception:
                logger.warning(
                    "Failed to configure unified persistence; falling back to per-store defaults",
                    exc_info=True,
                )
            try:
                from soothe.logging.audit_store import configure_audit_store

                configure_audit_store(self._config)
            except Exception:
                logger.warning(
                    "Failed to configure audit store; falling back to SQLite default",
                    exc_info=True,
                )
            try:
                from soothe_daemon.display.display_store import configure_display_card_store

                configure_display_card_store(self._config)
            except Exception:
                logger.warning(
                    "Failed to configure display card store; falling back to SQLite default",
                    exc_info=True,
                )

            # Pin the process-wide SQLite flush coordinator to the daemon main
            # loop before any worker thread starts. Without this, the singleton
            # asyncio.Event is lazily bound to the first worker's loop, and
            # subsequent workers hit "bound to a different event loop".
            try:
                from soothe.persistence.sqlite_loop_flush import (
                    SqliteLoopFlushCoordinator,
                )

                SqliteLoopFlushCoordinator.bind_main_loop(asyncio.get_running_loop())
            except Exception:
                logger.warning(
                    "Failed to bind SQLite loop flush coordinator to main loop",
                    exc_info=True,
                )

            # Open shared PostgreSQL pools before any SootheRunner / persist store
            # construction so durability metadata stores never borrow ``open=False`` pools.
            try:
                from soothe_daemon.persistence.pools import preopen_shared_postgres_pools

                await preopen_shared_postgres_pools(self._config, self._daemon_config)
            except Exception:
                logger.warning(
                    "Failed to pre-open shared PostgreSQL pools at startup",
                    exc_info=True,
                )

            # RFC-221: keep a utility SootheRunner for non-streaming ops
            # (create_persisted_thread, touch_thread_activity_timestamp, etc.).
            # Streaming is handled per-loop by LoopRunnerFactory — this instance
            # is never passed to astream().
            # (SootheRunner already imported at the top of this method.)
            try:
                identity_runtime = self._build_identity_runtime()
                self._runner = await asyncio.to_thread(
                    SootheRunner,
                    self._config,
                    identity_runtime=identity_runtime,
                )
            except Exception as exc:
                self._readiness_state = "error"
                self._readiness_message = str(exc)
                raise

            # RFC-221: LoopRunnerFactory creates one subprocess runner per loop_id.
            from soothe_daemon.runner.factory import LoopRunnerFactory

            try:
                self._runner_factory = LoopRunnerFactory(
                    self._daemon_config,
                    self._config,
                    identity_runtime=self._build_identity_runtime(),
                )
            except Exception as exc:
                self._readiness_state = "error"
                self._readiness_message = str(exc)
                raise

            # IG-713: job lifecycle notify (email / webhook / Feishu sinks).
            # The NotifyDispatcher is built from the daemon notify config and
            # is no longer wired through AutopilotService.
            try:
                from soothe_daemon.notify import build_notify_dispatcher_from_config

                self._notify_dispatcher = build_notify_dispatcher_from_config(
                    self._config.agent.rail.notify,
                    legacy_webhooks=self._config.agent.rail.webhooks,
                )
            except Exception:
                logger.exception("[Notify] failed to wire NotifyDispatcher")
                self._notify_dispatcher = None

            # RFC-229: Create daemon-owned CronService for scheduled jobs.
            # Cron dispatches via the loop-native submission path (loop_input
            # with autopilot_rail_id) — no AutopilotService dependency.
            try:
                from soothe_daemon.cron import CronService
                from soothe_daemon.cron.store_factory import create_cron_job_store

                self._cron_service = CronService(
                    config=self._config,
                    loop_input_dispatcher=self._loop_input_dispatcher,
                    persistence_manager=self._persistence_manager,
                    store=create_cron_job_store(self._config),
                    loop_cancel_hook=self._cancel_cron_dispatched_loop,
                )
                logger.info(
                    "[Cron] daemon-owned CronService constructed (monitoring loop will start)"
                )
            except Exception:
                logger.exception("[Cron] failed to construct daemon-owned CronService")
                self._cron_service = None

            # Reap orphaned process_pool subprocesses left after crashes / restarts.
            try:
                from soothe_daemon.persistence import reap_stale_soothe_worker_processes

                reap_stale_soothe_worker_processes()
            except Exception:
                logger.debug("Stale worker process cleanup skipped", exc_info=True)

            if self._config.skillify.enabled:
                try:
                    from soothe_daemon.skillify import start_skillify_service

                    if await start_skillify_service(self._config) is not None:
                        logger.info("[Skillify] Daemon service started")
                except Exception:
                    logger.warning("Failed to start Skillify service at startup", exc_info=True)

            if self._persistence_manager is None:
                if self._config.persistence.default_backend == "postgresql":
                    self._persistence_manager = (
                        await StrangeLoopCheckpointPersistenceManager.for_shared_checkpoint_pool(
                            self._config,
                            display_loop_purger=self._make_display_loop_purger(),
                        )
                    )
                else:
                    self._persistence_manager = StrangeLoopCheckpointPersistenceManager(
                        config=self._config,
                        display_loop_purger=self._make_display_loop_purger(),
                    )

            # RFC-221: pre-warm runner pool (process_pool or thread_pool).
            if self._daemon_config.loop_runner.runner_mode in ("process_pool", "thread_pool"):
                try:
                    await self._runner_factory.initialize_pool()
                except Exception as exc:
                    self._readiness_state = "error"
                    self._readiness_message = str(exc)
                    raise

            # RFC-412: Initialize MCP registry (daemon-singleton)
            if self._config.mcp_servers:
                try:
                    from soothe_nano.mcp.mcp_registry import MCPRegistry

                    self._mcp_registry = MCPRegistry(
                        servers=self._config.mcp_servers,
                        secret_resolver=self._config.secret_resolver,
                    )
                    await self._mcp_registry.initialize()
                    logger.info(
                        "[MCP] Registry initialized with %d server(s)",
                        len(self._config.mcp_servers),
                    )
                except Exception:
                    logger.warning("[MCP] Failed to initialize registry", exc_info=True)
                    self._mcp_registry = None

            # QueryEngine is created in __init__; runner is now available for queries
            # Initialize global cross-thread input history
            if self._config.logging.global_history.enabled:
                from soothe.logging.global_history import GlobalInputHistory

                self._global_history = GlobalInputHistory(
                    max_size=self._config.logging.global_history.max_size,
                    dedup_window=self._config.logging.global_history.dedup_window,
                )
                removed = self._global_history.cleanup_old_entries(
                    retention_days=self._config.logging.global_history.retention_days
                )
                if removed > 0:
                    logger.info("Cleaned up %d old global history entries", removed)
                logger.debug(
                    "Global input history initialized at %s", self._global_history.history_file
                )

            self._stop_event = asyncio.Event()
            self._running = True
            from datetime import UTC, datetime

            self._started_at = datetime.now(UTC).isoformat()

            self._channel_manager = ChannelManager(
                self._daemon_config,
                event_bus=self._event_bus,
                runner=self._runner,
                soothe_config=self._config,
                session_manager=self._session_manager,
                cron_service=self._cron_service,
                memory_profiler=self._memory_profiler,
                # Channels submit user turns through the loop-native path; without
                # these a channel can only publish an event nobody consumes.
                loop_input_dispatcher=self._loop_input_dispatcher,
                persistence_manager=self._persistence_manager,
            )
            self._channel_manager.set_message_handler(self._handle_transport_message)
            self._channel_manager.set_handshake_callback(self._get_handshake_messages)
            await self._channel_manager.start_all()

            self._cleanup_task = self._tracked_tasks.spawn(
                "periodic-cleanup", self._periodic_cleanup(), group="periodic"
            )
            from soothe_daemon.persistence.pools import uses_postgresql_persistence

            if uses_postgresql_persistence(self._config):
                self._postgres_pool_task = self._tracked_tasks.spawn(
                    "periodic-postgres-pool",
                    self._periodic_postgres_pool_maintenance(),
                    group="periodic",
                )
            self._inactivity_check_task = self._tracked_tasks.spawn(
                "periodic-inactivity-check",
                self._periodic_inactivity_check(),
                group="periodic",
            )
            gc_cfg = self._daemon_config.loop_gc
            if gc_cfg.enabled:
                self._loop_gc_task = self._tracked_tasks.spawn(
                    "periodic-loop-gc", self._periodic_loop_gc(), group="periodic"
                )
            recon_cfg = self._daemon_config.loop_status_reconciliation
            if recon_cfg.enabled:
                self._loop_status_reconciliation_task = self._tracked_tasks.spawn(
                    "periodic-loop-status-reconciliation",
                    self._periodic_loop_status_reconciliation(),
                    group="periodic",
                )
            reap_cfg = self._daemon_config.stale_worker_reap
            if self._daemon_config.loop_runner.runner_mode == "process_pool" and reap_cfg.enabled:
                self._stale_worker_reap_task = self._tracked_tasks.spawn(
                    "periodic-stale-worker-reap",
                    self._periodic_stale_worker_reap(),
                    group="periodic",
                )
            bg_gc_cfg = self._daemon_config.background_process_gc
            if bg_gc_cfg.enabled:
                self._background_process_gc_task = self._tracked_tasks.spawn(
                    "periodic-background-process-gc",
                    self._periodic_background_process_gc(),
                    group="periodic",
                )
            self._heartbeat_task = self._tracked_tasks.spawn(
                "periodic-heartbeat", self._periodic_heartbeat(), group="periodic"
            )
            self._queue_monitoring_task: asyncio.Task[None] = self._tracked_tasks.spawn(
                "periodic-queue-monitoring",
                self._periodic_queue_monitoring(),
                group="periodic",
            )
            # Periodic event bus cleanup to remove orphaned topics
            self._event_bus_cleanup_task = self._tracked_tasks.spawn(
                "periodic-event-bus-cleanup",
                self._periodic_event_bus_cleanup(),
                group="periodic",
            )
            if self._event_size_stats is not None:
                self._event_size_stats_task = self._tracked_tasks.spawn(
                    "periodic-event-size-stats",
                    self._periodic_event_size_stats(),
                    group="periodic",
                )

            # IG-807: re-enqueue durable loop inputs that never reached a
            # worker in the previous run, before auto-resume classification so
            # real user intent runs ahead of the synthetic resume prompt.
            try:
                recovered = await self._loop_input_dispatcher.recover_pending_inputs()
                if recovered:
                    logger.info("Re-enqueued %d persisted loop input(s)", recovered)
            except Exception:
                logger.warning("Durable loop-input recovery failed", exc_info=True)

            # Detect / optionally auto-resume incomplete loops from previous daemon run
            await self._detect_incomplete_threads()

            await self._broadcast(
                {
                    "type": "status",
                    "state": "idle",
                }
            )

            # RFC-229: Start CronService monitoring loop for scheduled jobs
            if self._cron_service is not None:
                try:
                    await self._cron_service.start()
                    logger.info("[Cron] monitoring loop started")
                except Exception:
                    logger.exception("[Cron] failed to start monitoring loop")

            self._readiness_state = "ready"
            self._readiness_message = None

            # Start memory profiler if enabled
            if self._memory_profiler is not None:
                self._memory_profiler.start()

            # Log startup banner with channel info
            _log_startup_banner(self._channel_manager)
        except Exception as exc:
            # Startup failed - cleanup and release PID lock
            self._readiness_state = "error"
            self._readiness_message = str(exc)
            logger.exception("Daemon startup failed")

            # Stop any partially initialized resources
            if self._channel_manager:
                await self._channel_manager.stop_all()
            if self._runner and hasattr(self._runner, "cleanup"):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._runner.cleanup(), timeout=_CLEANUP_TIMEOUT_S)

            # Release PID lock
            if self._pid_lock_fd is not None:
                release_pid_lock(self._pid_lock_fd)
                self._pid_lock_fd = None
            else:
                cleanup_pid()

            raise

    def daemon_info(self) -> dict[str, Any]:
        """Build the `daemon_info` RPC result.

        `daemon_id` is stable for one daemon process lifetime (`pid:start_time`)
        so clients can detect a daemon restart by comparing it across
        connections.
        """
        from soothe_daemon import __version__

        started_at = self._started_at or "unknown"
        return {
            "daemon_id": f"{os.getpid()}:{started_at}",
            "pid": os.getpid(),
            "started_at": started_at,
            "version": __version__,
            "readiness_state": self._readiness_state,
        }

    def build_connection_ack(
        self,
        *,
        accept_proto: list[str] | None = None,
        client_capabilities: list[str] | None = None,
    ) -> dict[str, Any]:
        """Build a `connection_ack` message.

        Negotiates protocol version and capabilities, then returns the
        ack envelope with daemon readiness state and heartbeat interval.

        Args:
            accept_proto: Protocol versions the client supports.
            client_capabilities: Capabilities the client declared.

        Returns:
            Wire-ready `connection_ack` message dict.
        """
        from soothe_daemon import __version__

        # Daemon-supported capabilities (RFC-450 §8.2)
        daemon_caps = ["streaming", "batch", "heartbeat", "receipts"]
        client_caps = client_capabilities or []
        negotiated_caps = [c for c in daemon_caps if c in client_caps]

        # Protocol version negotiation: pick highest both support
        supported = ["1"]
        accept = accept_proto if accept_proto is not None else ["1"]
        proto_version = next((v for v in supported if v in accept), None)

        if proto_version is None:
            result: dict[str, Any] = {
                "server_version": __version__,
                "protocol_version": "1",
                "capabilities": [],
                "readiness_state": "incompatible",
                "heartbeat_interval_ms": self._daemon_config.transports.websocket.heartbeat_interval_ms,
            }
        else:
            result = {
                "server_version": __version__,
                "protocol_version": proto_version,
                "capabilities": negotiated_caps,
                "readiness_state": self._readiness_state,
                "heartbeat_interval_ms": self._daemon_config.transports.websocket.heartbeat_interval_ms,
            }

        return {"proto": "1", "type": "connection_ack", "result": result}

    def _get_handshake_messages(self, _transport_client: Any) -> list[dict[str, Any]]:
        """Get initial messages for a new client connection.

        The protocol-1 handshake is client-initiated: the daemon waits for
        `connection_init` before sending `connection_ack`. This method
        returns only the initial `status` message; the ack is sent by the
        router when it processes `connection_init`.

        Args:
            _transport_client: Transport-specific client object (unused).

        Returns:
            List containing the initial status message.
        """
        initial_state = (
            "running" if self._has_active_queries() else ("idle" if self._running else "stopped")
        )
        initial_msg: dict[str, Any] = {
            "proto": "1",
            "type": "status",
            "state": initial_state,
            "input_history": [],
        }
        return [initial_msg]

    @staticmethod
    def _is_port_live(host: str, port: int) -> bool:
        """Check if a WebSocket server is accepting connections.

        Uses socket probe first (fast), falls back to lsof if needed.

        Args:
            host: Host address to check.
            port: TCP port number.

        Returns:
            True if port is accepting connections, False otherwise.
        """
        import socket as sock_mod

        # Primary: socket probe (fastest - no subprocess spawn)
        try:
            s = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
            s.settimeout(0.1)  # 100ms is sufficient for local check
            s.connect((host, port))
            s.close()
            return True
        except (ConnectionRefusedError, OSError, TimeoutError):
            pass  # Fall back to lsof

        # Fallback: lsof for cases where socket probe fails but port is bound
        import subprocess

        with contextlib.suppress(subprocess.TimeoutExpired, FileNotFoundError, ValueError):
            result = subprocess.run(
                ["lsof", "-i", f"TCP:{port}", "-t", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=0.2,  # 200ms timeout
                check=False,
            )
            return result.returncode == 0 and result.stdout.strip()

        return False

    def request_stop(self) -> None:
        """Thread-safe method to request daemon shutdown from any thread."""
        if self._stop_event is not None:
            loop = self._stop_event._loop  # type: ignore[attr-defined]
            loop.call_soon_threadsafe(self._stop_event.set)

    async def _detect_incomplete_threads(self) -> None:
        """Classify incomplete loops; optionally auto-resume.

        Replaces log-only detection. Cancel-by-age still runs via the classifier;
        resume requires `agent.loop.checkpoint.auto_resume_on_start`.
        """
        from soothe_daemon.runtime.auto_resume import recover_incomplete_loops

        try:
            await recover_incomplete_loops(self)
        except Exception:
            logger.debug("Incomplete loop recovery failed", exc_info=True)

    async def serve_forever(self) -> None:
        """Block until the daemon is stopped.

        Supports both signal-based shutdown (main thread) and thread-safe
        shutdown via `request_stop()` (background thread).
        """
        # Multi-channel architecture: channel manager owns all transports.
        if not self._channel_manager:
            return

        loop = asyncio.get_running_loop()

        try:
            signals = [signal.SIGTERM]
            if self._handle_sigint_shutdown:
                signals.append(signal.SIGINT)
            for sig in signals:
                loop.add_signal_handler(sig, self.request_stop)

            # SIGHUP handler for config reload (FMR-04)
            try:
                loop.add_signal_handler(signal.SIGHUP, self._on_sighup_reload)
                logger.debug("SIGHUP handler installed for config reload")
            except (ValueError, OSError):
                # SIGHUP not available on this platform (e.g., Windows)
                logger.debug("SIGHUP not available on this platform")
        except RuntimeError:
            logger.debug("Cannot set signal handlers (not main thread)")

        try:
            await self._stop_event.wait()
        finally:
            await self.stop()

    async def _periodic_cleanup(self) -> None:
        """Run cleanup every 24 hours."""
        from soothe.logging.audit_store import get_audit_store

        while self._running:
            await asyncio.sleep(24 * 3600)
            retention_days = 30
            max_size_mb = 100
            if self._thread_logger is not None:
                retention_days = self._thread_logger._retention_days
                max_size_mb = self._thread_logger._max_size_mb
            try:
                purged = get_audit_store().run_retention(
                    retention_days=retention_days,
                    max_size_mb=max_size_mb,
                )
                if purged > 0:
                    logger.info("Audit retention purged %d threads", purged)
            except Exception:
                logger.warning("Periodic cleanup failed", exc_info=True)

    async def _periodic_postgres_pool_maintenance(self) -> None:
        """Release idle connections on shared daemon pools (every 5 minutes)."""
        from soothe_daemon.persistence.pools import periodic_postgres_pool_maintenance

        await periodic_postgres_pool_maintenance(
            is_running=lambda: self._running,
            config=self._config,
        )

    async def _periodic_stale_worker_reap(self) -> None:
        """Reap orphaned process_pool subprocesses on a fixed interval."""
        from soothe_daemon.persistence.process_cleanup import periodic_stale_worker_reap

        reap_cfg = self._daemon_config.stale_worker_reap
        await periodic_stale_worker_reap(
            is_running=lambda: self._running,
            interval_s=reap_cfg.interval_seconds,
            daemon_pid=os.getpid(),
        )

    async def _periodic_background_process_gc(self) -> None:
        """Unlink stale spawn markers for known workspaces on a fixed interval."""
        from soothe.runner.shell_drain import gc_goal_runtime_markers

        cfg = self._daemon_config.background_process_gc
        while self._running:
            await asyncio.sleep(cfg.interval_seconds)
            if not self._running:
                break
            workspaces: set[str] = {str(self._daemon_workspace)}
            for thread_id in self._thread_registry.all_thread_ids():
                ws = self._thread_registry.get_workspace(thread_id)
                if ws is not None:
                    workspaces.add(str(ws))
            for ws in workspaces:
                try:
                    removed = await asyncio.to_thread(gc_goal_runtime_markers, ws)
                except Exception:
                    logger.warning(
                        "Periodic spawn-marker GC failed (workspace=%s)", ws, exc_info=True
                    )
                    continue
                if removed:
                    logger.info("GC removed %d stale spawn marker(s) under %s", removed, ws)

    async def _periodic_inactivity_check(self) -> None:
        """Check for inactive threads every hour and suspend them."""
        while self._running:
            await asyncio.sleep(3600)  # Check every hour
            try:
                await self._suspend_inactive_threads()
            except Exception:
                logger.warning("Periodic inactivity check failed", exc_info=True)

    async def _periodic_loop_gc(self) -> None:
        """Periodic loop GC: ephemeral pass + empty-loop pass per tick.

        Both passes share the per-loop purge helper. Loops appearing in both
        listings are purged once via de-duplication by `loop_id`.
        """
        from datetime import UTC, datetime, timedelta

        from soothe_daemon.runtime.loop_gc import purge_loop_execution_data
        from soothe_daemon.runtime.loop_reconcile import reconcile_orphan_loop_directories

        gc_cfg = self._daemon_config.loop_gc
        interval = float(gc_cfg.interval_seconds)
        while self._running:
            await asyncio.sleep(interval)
            if not self._running:
                break
            try:
                # Demote stale running zombies before GC candidate selection.
                # This flips status to ``idle`` so the row reflects reality,
                # and ensures the purge gate's liveness check sees a
                # consistent status. Even without this, the purge gate
                # checks ``_loop_has_active_runner`` directly, but running
                # the reconciler first keeps list_loops accurate and avoids
                # purging under a transient status.
                try:
                    await self._reconcile_stale_running_loops()
                except Exception:
                    logger.debug("Pre-GC status reconciliation failed", exc_info=True)

                now = datetime.now(UTC)
                idle_before_ephemeral = now - timedelta(hours=gc_cfg.ephemeral_idle_hours)
                idle_before_empty = now - timedelta(hours=gc_cfg.empty_idle_hours)

                expired_ephemeral = await self._persistence_manager.list_expired_ephemeral_loops(
                    idle_before_ephemeral,
                    limit=gc_cfg.batch_size,
                )
                empty_loops = await self._persistence_manager.list_empty_loops(
                    idle_before_empty,
                    limit=gc_cfg.batch_size,
                )
                if not expired_ephemeral and not empty_loops:
                    continue

                seen: set[str] = set()
                purged_ephemeral = 0
                purged_empty = 0

                for row in expired_ephemeral:
                    loop_id = str(row.get("loop_id") or "").strip()
                    if not loop_id or loop_id in seen:
                        continue
                    seen.add(loop_id)
                    if await purge_loop_execution_data(self, loop_id, row):
                        purged_ephemeral += 1

                for row in empty_loops:
                    loop_id = str(row.get("loop_id") or "").strip()
                    if not loop_id or loop_id in seen:
                        continue
                    seen.add(loop_id)
                    if await purge_loop_execution_data(self, loop_id, row):
                        purged_empty += 1

                if purged_ephemeral or purged_empty:
                    logger.info(
                        "Loop GC purged %d ephemeral, %d empty "
                        "(idle thresholds: ephemeral=%dh, empty=%dh)",
                        purged_ephemeral,
                        purged_empty,
                        gc_cfg.ephemeral_idle_hours,
                        gc_cfg.empty_idle_hours,
                    )

                removed_orphans = await reconcile_orphan_loop_directories(
                    self._persistence_manager,
                    limit=gc_cfg.batch_size,
                )
                if removed_orphans:
                    logger.info("Loop GC removed %d orphan loop directories", removed_orphans)
            except Exception:
                logger.warning("Loop GC failed", exc_info=True)

    async def _reconcile_stale_running_loops(self) -> int:
        """One-shot: demote stale `status="running"` rows whose runner is gone.

        A loop row qualifies as stale when ALL hold:
        * `status == "running"`
        * `updated_at` older than `stale_running_seconds`
        * `loop_id` is NOT in this daemon's active sets

        The runner heartbeat (see `_runner_strange_loop._start_loop_heartbeat`)
        ticks `updated_at` every ~30s while a goal is in flight, so loops
        that miss multiple heartbeat windows are presumed orphaned (daemon
        crash + restart, runner subprocess crash, etc.) and are demoted to
        `idle` so list_loops reflects reality.

        Returns the count of demoted loops. Called both by the periodic
        reconciliation task and by the GC tick (before candidate selection)
        so zombies are demoted before GC discovery, not only on the
        reconciler's own interval.
        """
        from datetime import UTC, datetime, timedelta

        from soothe_daemon.runtime.auto_resume import (
            _loop_has_active_runner,
            peek_clarification_pending,
        )

        cfg = self._daemon_config.loop_status_reconciliation
        stale_before = datetime.now(UTC) - timedelta(seconds=cfg.stale_running_seconds)
        rows = await self._persistence_manager.list_loops(
            status_filter="running",
            limit=cfg.batch_size,
        )
        if not rows:
            return 0

        protected: set[str] = set(self._active_stream_loop_ids)
        protected.update(getattr(self, "_auto_resume_protected_loop_ids", set()) or set())
        demoted = 0
        for row in rows:
            loop_id = str(row.get("loop_id") or "").strip()
            if not loop_id or loop_id in protected:
                continue
            # Double-check liveness: a loop may have started streaming since
            # the list_loops snapshot, or be protected by the query engine's
            # active-runner set even though it's not in the stream set.
            if _loop_has_active_runner(self, loop_id):
                continue
            updated_at_raw = row.get("updated_at")
            if not isinstance(updated_at_raw, str) or not updated_at_raw:
                continue
            try:
                # SQLite stores ISO with offset; PG list_loops returns isoformat too.
                updated_at = datetime.fromisoformat(updated_at_raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=UTC)
            if updated_at >= stale_before:
                continue
            # Skip loops parked on a pending clarification (AWAIT_USER /
            # plan-mode review). These have no active runner by design — the
            # runner exited after parking, waiting for user input to resume.
            # Demoting them kills the clarification flow and orphans goals.
            try:
                clar_pending = await peek_clarification_pending(self, loop_id)
            except Exception:
                clar_pending = None
            if clar_pending:
                logger.debug(
                    "Reconcile: skipping loop %s (pending clarification; "
                    "updated %s, no active runner but parked for user input)",
                    loop_id,
                    updated_at_raw,
                )
                continue
            try:
                await self._persistence_manager.update_loop_metadata(
                    loop_id, status="idle", force_status=True
                )
                # Close goal_records the crashed runner left in ``running`` —
                # without this, goal_2-style entries linger forever with no
                # ``completed_at``. force_status=True bypasses the RFC-225
                # goal-count guard that would otherwise silently drop the
                # loop-row status demote for any loop with goals.
                closed_goals = 0
                mark_fn = getattr(self._persistence_manager, "mark_running_goals_failed", None)
                if mark_fn is not None:
                    closed_goals = await mark_fn(loop_id)
                demoted += 1
                logger.info(
                    "Reconciled stale loop status: %s running -> idle "
                    "(last updated %s, threshold %ds, no active runner%s)",
                    loop_id,
                    updated_at_raw,
                    cfg.stale_running_seconds,
                    f", closed {closed_goals} orphaned goal(s)" if closed_goals else "",
                )
            except Exception:
                logger.warning(
                    "Failed to demote stale loop %s",
                    loop_id,
                    exc_info=True,
                )
        if demoted:
            logger.info(
                "Loop status reconciliation: demoted %d stale running loop(s)",
                demoted,
            )
        return demoted

    async def _periodic_loop_status_reconciliation(self) -> None:
        """Periodic task wrapper for `_reconcile_stale_running_loops`.

        Runs the one-shot reconciliation on its own interval. The GC tick
        also calls the one-shot method before candidate selection, so this
        task is the backstop for status correction when GC is not due.
        """
        cfg = self._daemon_config.loop_status_reconciliation
        interval = float(cfg.interval_seconds)
        while self._running:
            await asyncio.sleep(interval)
            if not self._running:
                break
            try:
                await self._reconcile_stale_running_loops()
            except Exception:
                logger.warning("Loop status reconciliation failed", exc_info=True)

    async def _periodic_event_size_stats(self) -> None:
        """Log EventBus wire-size distribution on a fixed interval.

        Stops emitting while no events have been published for
        `event_size_stats_idle_pause_seconds` (window is discarded without logging).
        """
        stats = self._event_size_stats
        if stats is None:
            return
        interval = float(self._daemon_config.event_size_stats_interval_seconds)
        idle_pause = float(self._daemon_config.event_size_stats_idle_pause_seconds)
        while self._running:
            await asyncio.sleep(interval)
            try:
                stats.emit_log_if_active(idle_pause_seconds=idle_pause, log_fn=logger.info)
            except Exception:
                logger.debug("event_size_stats periodic tick failed", exc_info=True)

    async def _periodic_event_bus_cleanup(self) -> None:
        """Periodically clean up orphaned event bus topics.

        Removes topics with no subscribers that were not properly cleaned up
        during unsubscribe (e.g., due to race conditions or early disconnects).
        Runs every 60 seconds to minimize memory overhead.
        """
        while self._running:
            await asyncio.sleep(60)  # Check every 60 seconds
            try:
                removed = await self._event_bus.cleanup_orphaned_topics()
                if removed > 0:
                    logger.info("Event bus cleanup: removed %d orphaned topics", removed)
            except Exception:
                logger.debug("Event bus cleanup failed", exc_info=True)

    async def _periodic_queue_monitoring(self) -> None:
        """Monitor queue depths and log warnings when near capacity."""
        while self._running:
            await asyncio.sleep(10)  # Check every 10 seconds
            try:
                # Check input queue depth
                max_queue_size = self._daemon_config.max_input_queue_size
                if max_queue_size > 0:  # Only check if limit is set
                    current_size = self._loop_input_dispatcher.total_queued()
                    threshold = int(max_queue_size * 0.8)  # 80% threshold
                    if current_size > threshold:
                        logger.warning(
                            "Loop input queues near capacity: %d/%d (%.1f%%)",
                            current_size,
                            max_queue_size,
                            (current_size / max_queue_size) * 100,
                        )

                # Check event queue depths per client
                if self._session_manager:
                    async with self._session_manager._lock:
                        for client_id, session in self._session_manager._sessions.items():
                            event_queue_size = session.event_queue.qsize()
                            event_queue_max = 10000  # Default maxsize
                            event_threshold = int(event_queue_max * 0.8)
                            if event_queue_size > event_threshold:
                                # Set client_id context for full ID in daemon.log
                                set_client_id(client_id)
                                logger.warning(
                                    "Client %s event queue near capacity: %d/%d (%.1f%%)",
                                    client_id,
                                    event_queue_size,
                                    event_queue_max,
                                    (event_queue_size / event_queue_max) * 100,
                                )
            except Exception:
                logger.warning("Periodic queue monitoring failed", exc_info=True)

    async def _periodic_heartbeat(self) -> None:
        """Broadcast heartbeat events to all subscribed clients.

        This prevents headless clients from timing out while the LLM is processing
        long requests. The heartbeat is only broadcast when a query is running.

        : Heartbeat is broadcast every 5 seconds.
        Skip heartbeat if stream is actively flowing (last broadcast < 5s).
        """
        from datetime import UTC, datetime
        from time import monotonic

        from soothe.events import DaemonHeartbeatEvent

        while self._running:
            await asyncio.sleep(_HEARTBEAT_INTERVAL_S)

            # Only send heartbeat when query is running (clients need it most)
            if not self._has_active_queries():
                continue

            # Smart heartbeat: skip if stream actively flowing
            now = monotonic()
            if now - self._last_broadcast_monotonic < _HEARTBEAT_INTERVAL_S:
                # Stream is active, heartbeat not needed
                continue

            try:
                state = "running" if self._has_active_queries() else "idle"
                active_loop_ids = set(self._active_stream_loop_ids)  # snapshot

                # Event payload uses empty thread_id; routing uses envelope ``loop_id``.
                heartbeat = DaemonHeartbeatEvent(
                    thread_id="",
                    timestamp=datetime.now(UTC).isoformat(),
                    state=state,
                )

                for loop_id in active_loop_ids:
                    await self._broadcast(
                        {
                            "type": "event",
                            "loop_id": loop_id,
                            "namespace": [],
                            "mode": "custom",
                            "data": heartbeat.to_dict(),
                        }
                    )
            except Exception:
                logger.debug("Heartbeat broadcast failed (client disconnected)")

    async def _suspend_inactive_threads(self) -> None:
        """Suspend threads that have been inactive for longer than the configured timeout."""
        if not self._runner:
            return

        from datetime import UTC, datetime, timedelta

        from soothe_nano.protocols.durability import ThreadFilter

        # Get timeout from config (in hours)
        timeout_hours = self._config.agent.protocols.durability.thread_inactivity_timeout_hours
        timeout_threshold = datetime.now(UTC) - timedelta(hours=timeout_hours)

        # Get all active threads
        active_threads = await self._runner.list_durability_threads(ThreadFilter(status="active"))

        suspended_count = 0
        for thread in active_threads:
            # Skip the currently active thread if it exists
            if (
                self._runner.current_thread_id
                and thread.thread_id == self._runner.current_thread_id
            ):
                continue

            # Check if thread has been inactive; normalize both sides to UTC
            # so aware-UTC `updated_at` never mixes with naive local time.
            updated_at = thread.updated_at
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=UTC)
            else:
                updated_at = updated_at.astimezone(UTC)

            if updated_at < timeout_threshold:
                try:
                    thread_manager = self._runner.thread_context_manager()
                    await thread_manager.suspend_thread(thread.thread_id)
                    suspended_count += 1
                    logger.info(
                        "Suspended inactive thread %s (last updated: %s)",
                        thread.thread_id,
                        thread.updated_at,
                    )
                except Exception:
                    logger.warning(
                        "Failed to suspend inactive thread %s",
                        thread.thread_id,
                        exc_info=True,
                    )

        if suspended_count > 0:
            logger.info(
                "Suspended %d inactive threads (timeout: %d hours)", suspended_count, timeout_hours
            )

    async def stop(self) -> None:
        """Shut down the daemon gracefully.

        The singleton PID lock is released in a ``finally`` block so it is
        always freed — even when a background-task cancellation or pool
        teardown raises mid-shutdown. Without this, a timed-out ``stop()``
        leaves the lock held and poisons every subsequent ``start()`` with
        ``RuntimeError: Another Soothe daemon is already running``.
        """
        self._readiness_state = "stopped"
        self._readiness_message = None
        self._running = False

        try:
            await self._stop_internal()
        finally:
            # Release singleton lock and clean up files unconditionally.
            # ``_stop_internal`` may raise (e.g. CancelledError from a stuck
            # pool worker), but the PID lock must still be released so the
            # next daemon can start.
            if self._pid_lock_fd is not None:
                release_pid_lock(self._pid_lock_fd)
                self._pid_lock_fd = None
            else:
                cleanup_pid()
        logger.info("Soothe daemon stopped")

    async def _stop_internal(self) -> None:
        """Perform the graceful shutdown steps (everything except PID lock release).

        Raises propagate to :meth:`stop`, which releases the PID lock in its
        ``finally`` block. Keeping the lock release out of this method ensures
        a partial shutdown never strands the singleton lock.
        """
        # Stop memory profiler if running
        if self._memory_profiler is not None:
            self._memory_profiler.stop()

        # Stop config watcher if enabled (FMR-04)
        if self._config_watcher is not None:
            self._config_watcher.stop()
            self._config_watcher = None

        # RFC-229: Stop CronService monitoring loop
        if self._cron_service is not None:
            try:
                await self._cron_service.stop()
            except Exception:
                logger.warning("[Cron] stop raised during shutdown", exc_info=True)

        await self._loop_input_dispatcher.shutdown()

        # IG-807: persist per-loop outbound event seq so the counter does
        # not rewind across restarts (client seq floors are process-local).
        try:
            await self._query_engine.flush_loop_seqs()
        except Exception:
            logger.debug("Loop event-seq flush on shutdown failed", exc_info=True)

        # Cancel and await every tracked background task (periodic loops,
        # auto-resume release). One drain replaces the per-name ladder so a
        # newly added task cannot silently leak past shutdown.
        try:
            await self._tracked_tasks.drain(timeout=_TASK_DRAIN_TIMEOUT_S)
        except Exception:
            logger.warning("Tracked background task drain failed", exc_info=True)

        self._cleanup_task = None
        self._postgres_pool_task = None
        self._inactivity_check_task = None
        self._loop_gc_task = None
        self._loop_status_reconciliation_task = None
        self._stale_worker_reap_task = None
        self._background_process_gc_task = None
        self._heartbeat_task = None
        self._event_size_stats_task = None
        self._event_bus_cleanup_task = None
        if hasattr(self, "_queue_monitoring_task"):
            self._queue_monitoring_task = None
        if getattr(self, "_auto_resume_release_task", None) is not None:
            self._auto_resume_release_task = None

        # Drain per-client dispatch tasks so in-flight envelope handling ends
        # before the transports and runners go away.
        dispatch_tasks = [
            task
            for tasks in self._dispatch_tasks.values()
            for task in list(tasks)
            if not task.done()
        ]
        for task in dispatch_tasks:
            task.cancel()
        if dispatch_tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait(dispatch_tasks, timeout=_TASK_DRAIN_TIMEOUT_S)
        self._dispatch_tasks.clear()

        # Drain in-flight loop-cancel turns and any seq-persist work they
        # scheduled after the flush above.
        for drain in (
            getattr(self._query_engine, "drain_cancel_tasks", None),
            getattr(self._query_engine, "drain_seq_persist_tasks", None),
        ):
            if drain is None:
                continue
            try:
                await drain()
            except Exception:
                logger.warning("Query engine task drain failed", exc_info=True)

        # Cancel any running query task
        if self._current_query_task and not self._current_query_task.done():
            self._current_query_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._current_query_task

        # Skip stopped status broadcast - daemon shutdown disconnects all clients anyway
        # No need to broadcast globally; clients will receive connection close event

        # Clean up runner resources with a timeout
        if self._runner and hasattr(self._runner, "cleanup"):
            try:
                await asyncio.wait_for(self._runner.cleanup(), timeout=_CLEANUP_TIMEOUT_S)
            except TimeoutError:
                logger.warning("Runner cleanup timed out after %.1fs", _CLEANUP_TIMEOUT_S)
            except Exception:
                logger.debug("Failed to cleanup runner", exc_info=True)

        # RFC-221 enhancement: shutdown runner pool and shared PG pools
        if hasattr(self, "_runner_factory") and self._runner_factory:
            try:
                await self._runner_factory.shutdown_pool()
            except Exception:
                logger.debug("Failed to shutdown runner pool", exc_info=True)

        # RFC-412: Shutdown MCP registry
        if self._mcp_registry is not None:
            try:
                await self._mcp_registry.shutdown(deadline_seconds=_CLEANUP_TIMEOUT_S)
                logger.info("[MCP] Registry shutdown complete")
            except Exception:
                logger.warning("[MCP] Registry shutdown error", exc_info=True)

        if self._config.skillify.enabled:
            try:
                from soothe_daemon.skillify import stop_skillify_service

                await stop_skillify_service()
                logger.info("[Skillify] Service shutdown complete")
            except Exception:
                logger.warning("[Skillify] Service shutdown error", exc_info=True)

        try:
            from soothe_daemon.persistence import reap_stale_soothe_worker_processes

            reap_stale_soothe_worker_processes()
        except Exception:
            logger.debug("Stale worker cleanup on shutdown skipped", exc_info=True)

        # Close shared persistence manager
        if self._persistence_manager is not None:
            with contextlib.suppress(Exception):
                await self._persistence_manager.close()

        try:
            # Skip SQLite WAL housekeeping when the process is in PostgreSQL mode.
            if self._config.persistence.default_backend != "postgresql":
                from soothe.persistence.sqlite_loop_flush import SqliteLoopFlushCoordinator
                from soothe.sloop.checkpoints.shared_pool import (
                    close_shared_sqlite_backend_instance,
                )
                from soothe_nano.persistence.sqlite_runtime import SqliteRuntimeRegistry

                await SqliteLoopFlushCoordinator.close_shared_instance()
                await close_shared_sqlite_backend_instance()
                await SqliteRuntimeRegistry.close_all()
        except Exception:
            logger.debug("SQLite Runtime shutdown skipped", exc_info=True)

        # Clean up anonymous workspace directories
        cleanup_anonymous_workspaces()

        # Stop channel manager
        if self._channel_manager:
            await self._channel_manager.stop_all()

        # Shutdown default executor
        if hasattr(self, "_default_executor") and self._default_executor:
            self._default_executor.shutdown(wait=True)
            logger.debug("Default executor shut down")

    # -- broadcast ----------------------------------------------------------

    def _stamp_active_turn_on_broadcast(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Attach `turn_id`/`seq` when a query turn is actively broadcasting.

        Card mutations and other paths call `_broadcast` directly and historically
        omitted `turn_id`. Bound clients drop those frames (turn-id filter).
        Only stamp from `_broadcast_turn_generation` (active stream), never from
        the lasting `_loop_turn_generation` counter — pre-admit early `running`
        must keep an empty `turn_id`.
        """
        lid = str(msg.get("loop_id") or "").strip()
        if not lid or str(msg.get("turn_id") or "").strip():
            return msg
        qe = getattr(self, "_query_engine", None)
        if qe is None:
            return msg
        active = getattr(qe, "_broadcast_turn_generation", None)
        if not isinstance(active, dict):
            return msg
        gen = active.get(lid)
        if gen is None or int(gen) <= 0:
            return msg
        stamp = getattr(qe, "_loop_scoped_client_message", None)
        if not callable(stamp):
            return msg
        return stamp(lid, msg, turn_generation=int(gen))

    async def _broadcast(self, msg: dict[str, Any]) -> None:
        """Route events to loop subscribers (and global only for explicit daemon-wide messages).

        Client-visible delivery is keyed strictly by `loop_id` on the message envelope.
        Internal CoreAgent `thread_id` is not used to infer routing.
        """
        # Track last broadcast for smart heartbeat
        from time import monotonic

        self._last_broadcast_monotonic = monotonic()

        msg = self._stamp_active_turn_on_broadcast(msg)
        msg_type = msg.get("type", "")
        lid = str(msg.get("loop_id") or "").strip()

        from soothe.events import REGISTRY
        from soothe.events.visibility import (
            decide_client_wire_visibility,
            event_type_from_wire_message,
        )

        event_type_for_meta = event_type_from_wire_message(msg) or msg_type
        event_meta = REGISTRY.get_meta(event_type_for_meta) if event_type_for_meta else None
        decision = decide_client_wire_visibility(msg, event_meta=event_meta)
        if not decision.visible:
            suppressed = getattr(self, "_internal_events_suppressed", 0) + 1
            self._internal_events_suppressed = suppressed
            if suppressed % 500 == 1:
                logger.debug(
                    "Suppressing non-client-visible event broadcast "
                    "(type=%s, kind=%s, reason=%s, total=%d)",
                    event_type_for_meta,
                    decision.kind.value,
                    decision.reason,
                    suppressed,
                )
            return

        if lid:
            await self._event_bus.publish(loop_event_topic(lid), msg, event_meta=event_meta)
            await self._session_manager.wake_senders_for_loop(lid)
            return

        # Unscoped daemon-wide frames only (never infer scope from thread_id).
        if msg_type == "status" and msg.get("state") in ("idle", "ready", "stopped", "detached"):
            await self._event_bus.publish("global", msg, event_meta=None)
            return

        if msg_type == "command_response":
            await self._event_bus.publish("global", msg, event_meta=None)
            return

        logger.warning(
            "Dropping broadcast: missing loop_id for scoped delivery (type=%s, state=%s)",
            msg_type,
            msg.get("state"),
        )

    def _has_active_queries(self) -> bool:
        """Return True when one or more background query tasks are running."""
        return bool(self._active_threads)

    def _handle_transport_message(self, client_id: str, msg: dict[str, Any]) -> None:
        """Handle incoming message from any transport.

        This method routes messages from the transport layer to the
        existing message handling logic with concurrency control.

        Args:
            client_id: Unique client identifier
            msg: Message dict from a transport client.
        """
        # Create a task with semaphore control and tracking. A per-client SET
        # (not a slot) so an earlier task completing cannot delete a
        # successor's entry from the registry.
        task = asyncio.create_task(self._dispatch_with_semaphore(client_id, msg))
        tasks = self._dispatch_tasks.setdefault(client_id, set())
        tasks.add(task)
        # Auto-cleanup when task completes
        task.add_done_callback(lambda t: self._dispatch_tasks.get(client_id, set()).discard(t))

    async def _dispatch_with_semaphore(self, client_id: str, msg: dict[str, Any]) -> None:
        """Dispatch message with semaphore control and proper cleanup.

        Validates the message at the transport boundary before
        dispatching to the router. This is the final defense-in-depth check;
        transport paths (WebSocket channel, asyncio TCP) also validate before
        reaching this method.

        Args:
            client_id: Unique client identifier
            msg: Message dict from a transport client.
        """
        async with self._dispatch_semaphore:
            try:
                # Defense-in-depth: validate before dispatch (RFC-450 §6.4).
                # Transport paths already validate, but this ensures no path
                # skips validation.
                from soothe_daemon.protocol import ErrorCode, build_error_response, validate_message

                errors = validate_message(msg)
                if errors:
                    error_msg = build_error_response(
                        ErrorCode.INVALID_PARAMS,
                        "Invalid params",
                        request_id=msg.get("request_id") or msg.get("id"),
                        data={"errors": errors},
                    )
                    await self._send_client_message(client_id, error_msg)
                    return
                await self._message_router.dispatch(client_id, msg)
            except asyncio.CancelledError:
                logger.debug("Dispatch cancelled for client %s", client_id)
                raise
            except Exception:
                logger.exception("Error dispatching message for client %s", client_id)

    async def _cleanup_dispatch_tasks(self, client_id: str) -> None:
        """Cancel pending dispatch tasks for disconnected client.

        Args:
            client_id: Client identifier being disconnected
        """
        # Set client_id context for full ID in daemon.log
        set_client_id(client_id)
        # Drop the router's per-client state (handshake, auth negotiation) so
        # disconnected clients do not leak entries there.
        router_forget = getattr(self._message_router, "forget_client", None)
        if callable(router_forget):
            router_forget(client_id)
        tasks = self._dispatch_tasks.pop(client_id, set())
        if tasks:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            logger.debug("Cancelled dispatch task(s) for client %s", client_id)

    # -- static helpers -----------------------------------------------------

    @staticmethod
    def is_running() -> bool:
        """Check if a daemon is already running.

        Checks:
        1. PID file with valid process (fast, no config loading)
        2. WebSocket port accepting connections (fallback)
        """
        ws_host, ws_port = SootheDaemon._default_ws_endpoint()

        # 1. Check PID file first (fastest)
        if SootheDaemon._read_live_pid_from_file() is not None:
            return True

        # 2. Check WebSocket port (fallback when no PID file)
        return SootheDaemon._is_port_live(ws_host, ws_port)

    @staticmethod
    def _find_port_process(port: int) -> int | None:
        """Find PID of process listening on a TCP port using lsof.

        Args:
            port: TCP port number.

        Returns:
            PID if found, None otherwise.
        """
        from soothe_daemon.bootstrap.port_lookup import find_listening_pid

        return find_listening_pid(port)

    @staticmethod
    def stop_running(timeout: float = _STOP_TIMEOUT_S) -> bool:
        """Send SIGTERM to the running daemon and wait for it to stop.

        Escalates to SIGKILL if the daemon does not exit within *timeout*
        seconds.

        Checks PID file first, then falls back to finding the process
        by port (to handle orphan daemons with missing PID files).

        Args:
            timeout: Maximum seconds to wait before SIGKILL escalation.

        Returns:
            True if a signal was sent and daemon stopped, False if no daemon found.
        """
        stopped = False
        pid: int | None = None

        # 1. Try PID file first (fastest, most reliable)
        pf = pid_path()
        if pf.exists():
            try:
                pid = int(pf.read_text().strip())
                os.kill(pid, signal.SIGTERM)
                stopped = SootheDaemon._wait_for_pid_exit(pid, timeout)
            except (ValueError, ProcessLookupError, PermissionError):
                pass

        # 2. Fallback: find orphan by port (PID file missing/stale)
        if not stopped:
            _, ws_port = SootheDaemon._default_ws_endpoint()
            orphan_pid = SootheDaemon._find_port_process(ws_port)
            if orphan_pid is not None and orphan_pid != pid:
                logger.info(
                    "Found orphan daemon on port %d (PID: %d), stopping", ws_port, orphan_pid
                )
                try:
                    os.kill(orphan_pid, signal.SIGTERM)
                    stopped = SootheDaemon._wait_for_pid_exit(orphan_pid, timeout)
                except (ProcessLookupError, PermissionError):
                    # Process already gone
                    stopped = True

        # Only remove the PID file after a confirmed stop. Cleaning it up on
        # failure creates "orphan — PID file missing" daemons that are harder
        # to stop on the next attempt.
        if stopped:
            cleanup_pid()
        return stopped

    @staticmethod
    def _default_ws_endpoint() -> tuple[str, int]:
        """Resolve daemon WebSocket host/port from config with safe defaults."""
        host = "127.0.0.1"
        port = 8765
        with contextlib.suppress(Exception):
            from soothe_daemon.config import SootheDaemonConfig

            cfg = SootheDaemonConfig.from_default_yaml()
            host = cfg.transports.websocket.host
            port = cfg.transports.websocket.port
        return host, port

    @staticmethod
    def _read_live_pid_from_file() -> int | None:
        """Return live daemon PID from pidfile, cleaning stale files."""
        pf = pid_path()
        if not pf.exists():
            return None
        try:
            pid = int(pf.read_text().strip())
            os.kill(pid, 0)
            return pid
        except (ValueError, ProcessLookupError, PermissionError):
            cleanup_pid()
            return None

    @staticmethod
    def _wait_for_pid_exit(pid: int, timeout: float) -> bool:
        """Wait for a process to exit, escalating to SIGKILL if needed.

        Args:
            pid: Process ID to wait for.
            timeout: Maximum seconds before SIGKILL escalation.

        Returns:
            True if process exited, False if still running.
        """
        import time

        start_time = time.time()
        while time.time() - start_time < timeout:
            try:
                os.kill(pid, 0)
                time.sleep(0.2)
            except ProcessLookupError:
                return True
            except PermissionError:
                time.sleep(0.2)

        # SIGKILL escalation
        logger.debug("Daemon did not stop within %.1f seconds, sending SIGKILL", timeout)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)

        # Brief wait for SIGKILL to take effect
        for _ in range(10):
            try:
                os.kill(pid, 0)
                time.sleep(0.1)
            except ProcessLookupError:
                return True

        return False
