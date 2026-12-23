"""Loop-scoped isolation for the daemon client plane."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import uuid
from pathlib import Path
from typing import Any

from soothe.workspace import resolve_daemon_workspace, resolve_loop_workspace

from soothe_daemon.bootstrap.logging import set_loop_id

logger = logging.getLogger(__name__)

_DURABLE_ID_KEY = "__durable_id"


@dataclasses.dataclass(frozen=True, slots=True)
class LoopInputMessage:
    """One message on the per-loop input queue.

    Field names are the queue payload's JSON keys, so the durable row and the
    command/follow-on handlers see the same vocabulary as before. `None` fields
    are omitted by `to_wire_dict`; `durable_id` maps to the explicit
    `__durable_id` marker used by the write-ahead store and is never persisted.

    Attributes:
        type: Queue message kind (`input`, `command`, follow-on signals, ...).
        text: User turn text for `input` messages.
        content: Raw content for wire-shaped `loop_input` messages.
        client_id: Originating client, or `None` for daemon-owned turns.
        attachments: Normalized image attachments.
        durable_id: Id of the durable row backing this in-memory message.
    """

    type: str = "input"
    text: str | None = None
    content: Any = None
    client_id: str | None = None
    attachments: list[dict[str, Any]] | None = None
    cmd: str | None = None
    request_id: Any = None
    id: Any = None
    proto: str | None = None
    command: str | None = None
    params: dict[str, Any] | None = None
    loop_id: str | None = None
    follow_on_id: str | None = None
    as_mode: str | None = None
    follow_on: dict[str, Any] | None = None
    preferred_subagent: str | None = None
    intake_scope: str | None = None
    model: str | None = None
    model_params: dict[str, Any] | None = None
    router_profile: str | None = None
    intent_hint: str | None = None
    response_schema: dict[str, Any] | None = None
    response_schema_name: str | None = None
    response_schema_strict: bool | None = None
    clarification_mode: str | None = None
    interaction_mode: str | None = None
    clarification_answer: bool | None = None
    clarification_answers: list[str] | None = None
    resume_interrupted: bool | None = None
    auto_enqueued_exec: bool | None = None
    approved_plan_path: str | None = None
    autopilot_rail_id: str | None = None
    cron_job_id: str | None = None
    _approved_plan_path: str | None = None
    _auto_enqueued_exec: bool | None = None
    _follow_on_id: str | None = None
    durable_id: str | None = None

    def to_wire_dict(self) -> dict[str, Any]:
        """Project to the queue payload dict at dict-shaped internal boundaries."""
        data = {
            key: value
            for key, value in dataclasses.asdict(self).items()
            if value is not None and key != "durable_id"
        }
        if self.durable_id is not None:
            data[_DURABLE_ID_KEY] = self.durable_id
        return data

    @classmethod
    def from_wire_dict(cls, data: dict[str, Any]) -> LoopInputMessage:
        """Rebuild a message from a durable JSON row or a flat payload dict.

        Unknown keys are dropped: the durable row is the only dict-shaped
        boundary and its keys are owned by this struct.
        """
        known = {field.name for field in dataclasses.fields(cls)}
        kwargs = {key: value for key, value in data.items() if key in known}
        durable_id = data.get(_DURABLE_ID_KEY)
        if durable_id is not None:
            kwargs["durable_id"] = str(durable_id)
        return cls(**kwargs)


async def bind_execution_thread_for_loop(daemon: Any, loop_id: str) -> str:
    """Bind the loop's checkpoint thread and return its id."""
    # Set loop_id in logging context for full ID in daemon.log
    set_loop_id(loop_id)

    # Check loop exists in DB
    metadata = await daemon._persistence_manager.get_loop_metadata(loop_id)
    if metadata is None:
        msg = f"Loop {loop_id} not found"
        raise RuntimeError(msg)

    # RFC-223 / IG-764: main thread id == loop id. No ``thread_ids`` history is
    # maintained — fork threads (execute-step, synth, intake) use random opaque
    # ids built by ``orchestrator/checkpoint.py`` and are reachable via the
    # shared checkpointer, not indexed in loop metadata. Only normalize the
    # ``current_thread_id`` here.
    thread_id = loop_id
    if str(metadata.get("current_thread_id") or "").strip() != thread_id:
        try:
            # No `status` here: StrangeLoop's `begin_goal` is the authoritative
            # running-writer. A pre-query running mark on a goal-less loop row
            # reads as a running checkpoint with no history on the next load
            # and forces a full checkpoint re-initialization.
            await daemon._persistence_manager.update_loop_metadata(
                loop_id,
                current_thread_id=thread_id,
            )
        except Exception as e:
            logger.warning("Failed to update loop metadata for %s: %s", loop_id, e)

    daemon._thread_registry.ensure(thread_id, is_draft=False)

    raw_user = metadata.get("user_id") or metadata.get("user")
    raw_client_ws = metadata.get("client_workspace")
    raw_client_ws_id = metadata.get("client_workspace_id")

    user = str(raw_user).strip() if raw_user else None
    client_ws = str(raw_client_ws).strip() if raw_client_ws else None
    client_ws_id = str(raw_client_ws_id).strip() if raw_client_ws_id else None
    workspace_mapping = metadata.get("workspace_mapping")
    if not isinstance(workspace_mapping, dict):
        workspace_mapping = None

    # Trust persisted current_workspace — already contains the container path
    # from loop_new. Only re-resolve when the field is missing (legacy or corrupt).
    persisted_workspace = metadata.get("current_workspace")
    if persisted_workspace and str(persisted_workspace).strip():
        loop_workspace = Path(str(persisted_workspace).strip())
    else:
        try:
            loop_workspace = resolve_loop_workspace(
                loop_id=loop_id,
                client_workspace=client_ws,
                user_id=user,
                client_workspace_id=client_ws_id,
                workspace_mapping=workspace_mapping,
            )
        except ValueError as e:
            logger.warning(
                "Loop %s: workspace resolution failed (%s); falling back to daemon workspace",
                loop_id,
                e,
            )
            loop_workspace = resolve_daemon_workspace()

    daemon._thread_registry.set_workspace(thread_id, loop_workspace)
    daemon._thread_registry.set_thread_loop(thread_id, loop_id)

    # RFC-221: set_current_thread_id() removed — thread binding is passed via LoopRunRequest
    # and applied inside the per-loop subprocess. The utility _runner singleton is no longer
    # mutated here, eliminating the data race under concurrent loop execution.
    return str(thread_id)


class LoopInputDispatcher:
    """Isolated input/command processing: one queue and worker task per `loop_id`.

    Queued payloads are written to the durable loop-input store before they
    enter the in-memory queue: a worker deletes the durable row
    when it picks a message up (complete-before-process), so pending rows
    survive both graceful restarts and crashes and are re-enqueued on startup
    by :meth:`recover_pending_inputs`.
    """

    def __init__(self, daemon: Any, *, max_queue_size: int) -> None:
        self._daemon = daemon
        self._max_queue_size = max_queue_size if max_queue_size > 0 else 0
        self._queues: dict[str, asyncio.Queue[LoopInputMessage]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()
        self._shutting_down: bool = False
        # Durable write-ahead store (IG-807). None → memory-only fallback.
        self._store: Any | None = None
        # Approximate count of durable rows not yet picked up by a worker
        # (visible to queue monitoring via `total_queued`).
        self._durable_pending = 0

    def _durable_store(self) -> Any | None:
        """Lazily build the durable store; failures degrade to memory-only."""
        if self._store is not None:
            return self._store
        try:
            from soothe_daemon.persistence.loop_input_store import create_loop_input_store

            store = create_loop_input_store(self._daemon._config)
        except Exception:
            logger.warning(
                "Durable loop-input store unavailable; queued input will not survive restarts",
                exc_info=True,
            )
            return None
        self._store = store
        return store

    def total_queued(self) -> int:
        """Approximate sum of pending items across loop queues (for metrics).

        Includes durable rows not yet picked up by a worker, so
        queue monitoring also sees restart-survivable backlog.
        """
        return sum(q.qsize() for q in self._queues.values()) + self._durable_pending

    async def enqueue(self, loop_id: str, message: LoopInputMessage) -> None:
        """Enqueue a message for the given loop; starts a worker on first use.

        The payload is persisted to the durable store first so a
        restart re-enqueues the original payload. Silently drops the message if
        shutdown has already been initiated so that concurrent callers cannot
        create new orphan workers after the snapshot in `shutdown()` has been
        taken. The queue reference is also re-checked after the (unlocked)
        put: if `cleanup_loop`/`shutdown` ran while the message was being
        queued, the message is dropped with a warning instead of silently
        vanishing into an orphaned queue (its durable row stays pending and is
        recovered on the next start).
        """
        async with self._lock:
            if self._shutting_down:
                logger.debug(
                    "LoopInputDispatcher shutting down; dropping message for loop %s",
                    loop_id,
                )
                return

        # IG-807: persist before the memory queue so a restart (graceful
        # or crash) can re-enqueue the original payload. Failures degrade to
        # memory-only — the enqueue path must never break.
        durable_id: str | None = None
        store = self._durable_store()
        if store is not None:
            from soothe_daemon.persistence.loop_input_store import serialize_durable_payload

            payload_json = serialize_durable_payload(message)
            if payload_json is None:
                logger.warning(
                    "Loop input for loop %s not persistable (oversized or non-serializable); "
                    "it will be lost if the daemon restarts before pickup",
                    loop_id,
                )
            else:
                durable_id = uuid.uuid4().hex
                try:
                    await store.enqueue(loop_id, durable_id, payload_json)
                except Exception:
                    logger.warning(
                        "Durable persist failed for loop %s input; continuing memory-only",
                        loop_id,
                        exc_info=True,
                    )
                    durable_id = None
                else:
                    self._durable_pending += 1

        queued = (
            dataclasses.replace(message, durable_id=durable_id)
            if durable_id is not None
            else message
        )
        queue = await self._enqueue_memory(loop_id, queued)
        if queue is None:
            return
        async with self._lock:
            if self._queues.get(loop_id) is not queue:
                logger.warning(
                    "LoopInputDispatcher cleaned up while enqueueing loop %s; "
                    "dropping orphaned message",
                    loop_id,
                )
                return

    async def shutdown(self) -> None:
        """Cancel all loop workers (daemon stop).

        Durable rows for not-yet-picked messages stay on disk; the next daemon
        start re-enqueues them via :meth:`recover_pending_inputs`.
        """
        async with self._lock:
            self._shutting_down = True  # prevent new enqueue() from spawning workers
            workers = list(self._workers.items())
            self._workers.clear()
            self._queues.clear()
        for _, task in workers:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._log_surviving_rows()

    async def _log_surviving_rows(self) -> None:
        """Log how many durable inputs will survive this shutdown."""
        store = self._store
        if store is None:
            return
        try:
            rows = await store.pending_rows()
        except Exception:
            logger.debug("Surviving durable-input count failed", exc_info=True)
            return
        if rows:
            logger.info(
                "%d queued loop input(s) persisted; will re-enqueue on next daemon start",
                len(rows),
            )

    async def recover_pending_inputs(self) -> int:
        """Re-enqueue durable payloads that never reached a worker (startup).

        Rows carry their original `__durable_id`, so they are deleted only when
        a worker picks them up — the queue is safe across repeated restarts.
        Returns the number of re-enqueued messages.
        """
        store = self._durable_store()
        if store is None:
            return 0
        try:
            rows = await store.pending_rows()
        except Exception:
            logger.warning("Durable input recovery read failed", exc_info=True)
            return 0
        if not rows:
            return 0
        recovered = 0
        for row in rows:
            loop_id = str(row.get("loop_id") or "").strip()
            message_id = str(row.get("id") or "").strip()
            if not loop_id or not message_id:
                continue
            try:
                payload = json.loads(row.get("payload") or "{}")
            except ValueError:
                logger.warning(
                    "Dropping corrupt durable input %s for loop %s", message_id[:8], loop_id
                )
                with contextlib.suppress(Exception):
                    await store.delete(message_id)
                continue
            if not isinstance(payload, dict):
                continue
            payload[_DURABLE_ID_KEY] = message_id
            await self._enqueue_memory(loop_id, LoopInputMessage.from_wire_dict(payload))
            recovered += 1
        if recovered:
            logger.info(
                "Recovered %d persisted loop input(s) from previous daemon run",
                recovered,
            )
        return recovered

    async def _enqueue_memory(
        self, loop_id: str, message: LoopInputMessage
    ) -> asyncio.Queue[LoopInputMessage] | None:
        """Put a message into the in-memory queue, spawning the worker if needed.

        Returns the target queue, or None when shutdown has already started.
        """
        async with self._lock:
            if self._shutting_down:
                logger.debug(
                    "LoopInputDispatcher shutting down; dropping message for loop %s",
                    loop_id,
                )
                return None
            if loop_id not in self._queues:
                q: asyncio.Queue[LoopInputMessage] = asyncio.Queue(
                    maxsize=self._max_queue_size if self._max_queue_size > 0 else 0
                )
                self._queues[loop_id] = q
                self._workers[loop_id] = asyncio.create_task(self._worker(loop_id, q))
            queue = self._queues[loop_id]
        await queue.put(message)
        return queue

    async def delete_parked_follow_on(self, loop_id: str) -> int:
        """Void durable `follow_on_park` rows for a loop (supersession).

        The park is a sticky durable dispatcher row replayed on restart, so
        clearing only the in-memory registry would let a superseded handoff
        re-surface. Returns the number of deleted rows.
        """
        store = self._durable_store()
        if store is None:
            return 0
        try:
            deleted = await store.delete_parked_follow_on(loop_id)
        except Exception:
            logger.warning(
                "Durable follow-on park void failed for loop %s",
                loop_id,
                exc_info=True,
            )
            return 0
        self._durable_pending = max(0, self._durable_pending - int(deleted))
        return int(deleted)

    async def delete_parked_follow_on_by_id(self, loop_id: str, follow_on_id: str) -> int:
        """Delete the park rows of one consumed (confirmed / dismissed) handoff."""
        store = self._durable_store()
        if store is None:
            return 0
        try:
            deleted = await store.delete_parked_follow_on_by_id(loop_id, follow_on_id)
        except Exception:
            logger.warning(
                "Durable follow-on park consume failed for loop %s",
                loop_id,
                exc_info=True,
            )
            return 0
        self._durable_pending = max(0, self._durable_pending - int(deleted))
        return int(deleted)

    async def delete_other_parked_follow_on(self, loop_id: str, keep_follow_on_id: str) -> int:
        """Delete every park row except the named handoff's (replacement)."""
        store = self._durable_store()
        if store is None:
            return 0
        try:
            deleted = await store.delete_other_parked_follow_on(loop_id, keep_follow_on_id)
        except Exception:
            logger.warning(
                "Durable follow-on park replacement failed for loop %s",
                loop_id,
                exc_info=True,
            )
            return 0
        self._durable_pending = max(0, self._durable_pending - int(deleted))
        return int(deleted)

    async def cleanup_loop(self, loop_id: str) -> None:
        """Remove queue and worker for a specific loop (loop deletion)."""
        async with self._lock:
            worker = self._workers.pop(loop_id, None)
            self._queues.pop(loop_id, None)
        if worker is not None and not worker.done():
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        store = self._durable_store()
        if store is not None:
            try:
                deleted = await store.delete_loop(loop_id)
                self._durable_pending = max(0, self._durable_pending - int(deleted))
            except Exception:
                logger.debug("Durable input cleanup failed for loop %s", loop_id, exc_info=True)
        logger.debug("Cleaned up input dispatcher state for loop %s", loop_id)

    async def _worker(self, loop_id: str, queue: asyncio.Queue[LoopInputMessage]) -> None:
        d = self._daemon
        while d._running and not self._shutting_down:
            try:
                msg = await queue.get()
            except asyncio.CancelledError:
                break
            # IG-807: the durable row is deleted once a worker owns the
            # message (complete-before-process). A crash after this point
            # loses that single in-flight message; the loop itself is resumed
            # by auto-resume. Re-processing a half-ingested turn would risk a
            # duplicate user message in loop history.
            #
            # RFC-LOOP-031 D6: `follow_on_park` rows are the exception — they
            # are sticky state, not one-shot work. They survive pickup and are
            # deleted only by confirm / dismiss / supersession, so a restart
            # between park and confirm rebuilds the registry.
            durable_id = msg.durable_id
            if durable_id and msg.type != "follow_on_park":
                store = self._durable_store()
                if store is not None:
                    with contextlib.suppress(Exception):
                        await store.delete(durable_id)
                    self._durable_pending = max(0, self._durable_pending - 1)
            try:
                await d._process_loop_input_message(loop_id, msg)
            except Exception:
                logger.exception("Loop worker failed for loop_id=%s", loop_id)

    async def drain_for_tests(self) -> None:
        """Cancel workers and clear queues (unit/integration tests only)."""
        await self.shutdown()


__all__ = [
    "LoopInputDispatcher",
    "LoopInputMessage",
    "bind_execution_thread_for_loop",
]
