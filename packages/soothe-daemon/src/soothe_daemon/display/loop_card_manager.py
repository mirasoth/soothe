"""Per-loop card ledger lifecycle, real-time binding, and reattach replay."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from soothe.display import card_binder
from soothe.display.card_binder import CARD_EVENT_TYPES
from soothe.display.card_ledger import (
    align_cards_preserving_ids,
    cards_to_mutations,
    diff_card_snapshots,
)
from soothe.display.snapshot_collapser import (
    fold_display_cards,
    repair_goal_segment_cards,
)
from soothe.display.snapshot_types import GoalDisplaySnapshot
from soothe.display.transcript_types import MessageData
from soothe_nano.core.events import (
    CARD_CREATED,
    CARD_FINALIZED,
    CARD_REPLAY_BEGIN,
    CARD_REPLAY_END,
    CARD_UPDATED,
)

from soothe_daemon.display.loop_card_ledger import LoopCardLedger
from soothe_daemon.display.loop_history_probe import filter_derivable_log_events
from soothe_daemon.display.step_card_reconcile import reconcile_step_card_groups

logger = logging.getLogger(__name__)

_CARD_OP_TO_WIRE = {
    "create": CARD_CREATED,
    "update": CARD_UPDATED,
    "finalize": CARD_FINALIZED,
}

_DERIVABLE_CUSTOM_KINDS = frozenset({"event", "tool_call", "tool_result", "conversation"})

_CARD_FLUSH_DEBOUNCE_MS_DEFAULT = 200
_STREAM_DEGRADED_REASON = "card_ingest_overflow"

# Cumulative overflow frames queued per loop (zero-loss deque path; not drops).
_card_ingest_overflow_total: dict[str, int] = defaultdict(int)


def get_card_ingest_overflow_metrics() -> dict[str, int]:
    """Return cumulative card-ingest overflow counts keyed by `loop_id`."""
    return dict(_card_ingest_overflow_total)


def reset_card_ingest_overflow_metrics() -> None:
    """Clear overflow counters (tests only)."""
    _card_ingest_overflow_total.clear()


# Dedicated executor for card binding (isolated from the general to_thread pool)
_card_bind_executor: ThreadPoolExecutor | None = None
_card_bind_max_workers = 4


def _get_card_bind_executor() -> ThreadPoolExecutor:
    """Return the dedicated card-bind executor (lazily initialized)."""
    global _card_bind_executor
    if _card_bind_executor is None:
        _card_bind_executor = ThreadPoolExecutor(
            max_workers=_card_bind_max_workers,
            thread_name_prefix="soothe-card-bind",
        )
    return _card_bind_executor


def shutdown_card_bind_executor() -> None:
    """Shutdown the card-bind executor on daemon stop."""
    global _card_bind_executor
    if _card_bind_executor is not None:
        _card_bind_executor.shutdown(wait=False)
        _card_bind_executor = None


@dataclass
class _BindingBuffers:
    messages: list[Any] = field(default_factory=list)
    log_events: list[dict[str, Any]] = field(default_factory=list)


_CARD_BIND_QUEUE_MAXSIZE = 500  # bounded per-loop ingest backlog


@dataclass
class _LoopIngestWorker:
    queue: asyncio.Queue[tuple[tuple[str, ...], str, Any] | None]
    task: asyncio.Task[None]
    overflow: deque[tuple[tuple[str, ...], str, Any]] = field(default_factory=deque)


@dataclass
class _LoopFlushScheduler:
    task: asyncio.Task[None] | None = None


class LoopCardManager:
    """Owns per-loop `LoopCardLedger` instances and real-time card binding."""

    def __init__(
        self,
        daemon: Any,
        *,
        ingest_queue_maxsize: int = _CARD_BIND_QUEUE_MAXSIZE,
        flush_debounce_ms: int = _CARD_FLUSH_DEBOUNCE_MS_DEFAULT,
    ) -> None:
        self._daemon = daemon
        self._ledgers: dict[str, LoopCardLedger] = {}
        self._buffers: dict[str, _BindingBuffers] = defaultdict(_BindingBuffers)
        self._ingest_workers: dict[str, _LoopIngestWorker] = {}
        self._flush_schedulers: dict[str, _LoopFlushScheduler] = defaultdict(_LoopFlushScheduler)
        self._ingest_queue_maxsize = max(1, int(ingest_queue_maxsize))
        self._flush_debounce_s = max(0.0, int(flush_debounce_ms) / 1000.0)
        self._ingest_lock = asyncio.Lock()
        self._stream_degraded_sent: set[str] = set()

    def overflow_depth(self, loop_id: str) -> int:
        """Current overflow deque depth for `loop_id` (0 when no worker)."""
        worker = self._ingest_workers.get(loop_id)
        if worker is None:
            return 0
        return len(worker.overflow)

    async def _notify_card_ingest_pressure(self, loop_id: str, overflow_depth: int) -> None:
        """Emit `stream_degraded` once per backpressure episode."""
        if overflow_depth <= 0 or loop_id in self._stream_degraded_sent:
            return
        self._stream_degraded_sent.add(loop_id)
        broadcast = getattr(self._daemon, "_broadcast", None)
        if broadcast is None:
            return
        total = _card_ingest_overflow_total.get(loop_id, 0)
        msg = {
            "type": "event",
            "loop_id": loop_id,
            "mode": "custom",
            "data": {
                "type": "stream_degraded",
                "reason": _STREAM_DEGRADED_REASON,
                "dropped_count": 0,
                "overflow_depth": overflow_depth,
                "overflow_total": total,
                "recoverable": True,
            },
        }
        try:
            await broadcast(msg)
        except Exception:
            logger.debug("Failed to emit stream_degraded for loop %s", loop_id, exc_info=True)

    def _maybe_clear_stream_degraded(self, loop_id: str, worker: _LoopIngestWorker) -> None:
        """Allow a new degradation signal after backlog drains."""
        if worker.overflow:
            return
        if worker.queue.qsize() >= max(1, int(worker.queue.maxsize * 0.5)):
            return
        self._stream_degraded_sent.discard(loop_id)

    async def stop_for_loop(self, loop_id: str) -> None:
        """Drop in-memory ledger and binding buffers for `loop_id`."""
        await self._shutdown_ingest_worker(loop_id)
        await self._cancel_debounced_flush(loop_id)
        state = self._buffers.get(loop_id)
        if state is not None and (state.messages or state.log_events):
            await self._flush_buffers_to_ledger(loop_id, state)
        self._ledgers.pop(loop_id, None)
        self._buffers.pop(loop_id, None)
        self._flush_schedulers.pop(loop_id, None)
        self._stream_degraded_sent.discard(loop_id)
        _card_ingest_overflow_total.pop(loop_id, None)

    async def _shutdown_ingest_worker(self, loop_id: str) -> None:
        async with self._ingest_lock:
            worker_state = self._ingest_workers.pop(loop_id, None)
        if worker_state is None:
            return
        task = worker_state.task
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _open_ledger(self, loop_id: str) -> LoopCardLedger:
        ledger = self._ledgers.get(loop_id)
        if ledger is None:
            ledger = LoopCardLedger(loop_id=loop_id)
            self._ledgers[loop_id] = ledger
        await ledger.ensure_loaded()
        return ledger

    async def ensure_for_loop(self, loop_id: str) -> LoopCardLedger:
        """Return the ledger for `loop_id`, loading persisted mutations from DB."""
        return await self._open_ledger(loop_id)

    async def record_user_prompt(self, loop_id: str, prompt: str) -> None:
        """Bind the initial user prompt card when a loop turn starts."""
        text = str(prompt or "").strip()
        if not text:
            return
        state = self._buffers[loop_id]
        state.messages = [m for m in state.messages if not isinstance(m, HumanMessage)]
        state.messages.insert(0, HumanMessage(content=text))
        await self._flush_buffers_to_ledger(loop_id, state)

    async def on_event(self, loop_id: str, event: dict[str, Any]) -> None:
        """Apply one derivable activity-log style event to the ledger."""
        rows = filter_derivable_log_events([event])
        if not rows:
            return
        state = self._buffers[loop_id]
        state.log_events.append(rows[0])
        await self._flush_buffers_to_ledger(loop_id, state)

    async def ingest_stream_tuple(
        self,
        loop_id: str,
        namespace: tuple[str, ...],
        mode: str,
        data: Any,
    ) -> None:
        """Queue one stream tuple for background card binding.

        Never blocks the daemon stream hot path. Failures are logged in the
        per-loop ingest worker.
        """
        if mode == "updates":
            return
        worker = await self._ensure_ingest_worker(loop_id)
        queue = worker.queue
        item = (namespace, mode, data)
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            worker.overflow.append(item)
            _card_ingest_overflow_total[loop_id] += 1
            depth = len(worker.overflow)
            if depth == 1 or depth % 200 == 0:
                logger.debug(
                    "Card ingest overflow depth=%d (queue=%d/%d) loop=%s total=%d",
                    depth,
                    queue.qsize(),
                    queue.maxsize,
                    loop_id,
                    _card_ingest_overflow_total[loop_id],
                )
            if depth == 1 or depth % 200 == 0:
                asyncio.create_task(
                    self._notify_card_ingest_pressure(loop_id, depth),
                    name=f"soothe-card-pressure-{loop_id[:16]}",
                )

    async def _ensure_ingest_worker(self, loop_id: str) -> _LoopIngestWorker:
        """Return the per-loop ingest worker, creating it when missing.

        The queue and its worker are returned as one unit so a concurrent
        ``stop_for_loop`` popping the entry can never leave the caller
        indexing a missing worker (no create-then-index TOCTOU).
        """
        async with self._ingest_lock:
            worker_state = self._ingest_workers.get(loop_id)
            if worker_state is not None:
                return worker_state
            queue: asyncio.Queue[tuple[tuple[str, ...], str, Any] | None] = asyncio.Queue(
                maxsize=self._ingest_queue_maxsize
            )
            overflow: deque[tuple[tuple[str, ...], str, Any]] = deque()
            task = asyncio.create_task(
                self._ingest_worker(loop_id, queue, overflow),
                name=f"soothe-card-ingest-{loop_id[:16]}",
            )
            worker_state = _LoopIngestWorker(
                queue=queue,
                task=task,
                overflow=overflow,
            )
            self._ingest_workers[loop_id] = worker_state
            return worker_state

    @staticmethod
    async def _next_ingest_item(
        queue: asyncio.Queue[tuple[tuple[str, ...], str, Any] | None],
        overflow: deque[tuple[tuple[str, ...], str, Any]],
    ) -> tuple[tuple[str, ...], str, Any] | None:
        """Drain overflow first, then the bounded queue (zero-loss ingest)."""
        if overflow:
            return overflow.popleft()
        try:
            return queue.get_nowait()
        except asyncio.QueueEmpty:
            return await queue.get()

    async def _ingest_worker(
        self,
        loop_id: str,
        queue: asyncio.Queue[tuple[tuple[str, ...], str, Any] | None],
        overflow: deque[tuple[tuple[str, ...], str, Any]],
    ) -> None:
        try:
            while True:
                item = await self._next_ingest_item(queue, overflow)
                if item is None:
                    break
                namespace, mode, data = item
                try:
                    await self._ingest_stream_tuple_now(loop_id, namespace, mode, data)
                except Exception:
                    logger.exception("Card ingest worker failed for loop %s", loop_id)
                worker_state = self._ingest_workers.get(loop_id)
                if worker_state is not None:
                    self._maybe_clear_stream_degraded(loop_id, worker_state)
        except asyncio.CancelledError:
            pending: list[tuple[tuple[str, ...], str, Any] | None] = list(overflow)
            overflow.clear()
            with contextlib.suppress(asyncio.QueueEmpty):
                while True:
                    pending.append(queue.get_nowait())
            for item in pending:
                if item is None:
                    continue
                namespace, mode, data = item
                with contextlib.suppress(Exception):
                    await self._ingest_stream_tuple_now(loop_id, namespace, mode, data)
            raise

    async def _ingest_stream_tuple_now(
        self,
        loop_id: str,
        namespace: tuple[str, ...],
        mode: str,
        data: Any,
    ) -> None:
        """Apply one stream tuple to in-memory buffers and flush to the ledger."""
        del namespace  # reserved for future namespace-aware binding
        if mode == "updates":
            return
        state = self._buffers[loop_id]
        changed = False
        if mode == "messages" and isinstance(data, (tuple, list)) and len(data) == 2:
            msg_wire = data[0]
            if isinstance(msg_wire, dict):
                changed = self._ingest_message_wire(state, msg_wire)
        elif mode == "custom" and isinstance(data, dict):
            kind = data.get("kind")
            if kind in _DERIVABLE_CUSTOM_KINDS:
                state.log_events.append(data)
                changed = True
            else:
                # Live wire frames are flat ``{"type": "soothe.cognition.*", ...}``
                # (no activity-log ``kind``). Normalize so the binder can project
                # intent / plan / step cognition cards onto the ledger.
                event_type = self._custom_event_type(data)
                if isinstance(event_type, str) and event_type in CARD_EVENT_TYPES:
                    # Single source: the binder's registry decides which wire
                    # events can become (or be consumed by) cards — a
                    # step-origin clarification request flips the owning step
                    # card to the paused phase (binder handles it).
                    state.log_events.append({"kind": "event", "data": dict(data)})
                    changed = True
        if changed:
            await self._schedule_debounced_flush(loop_id)

    @staticmethod
    def _custom_event_type(data: dict[str, Any]) -> str | None:
        event_type = data.get("type")
        if isinstance(event_type, str) and event_type.strip():
            return event_type.strip()
        nested = data.get("data")
        if isinstance(nested, dict):
            inner = nested.get("type")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
        return None

    async def _cancel_debounced_flush(self, loop_id: str) -> None:
        sched = self._flush_schedulers.get(loop_id)
        if sched is None or sched.task is None:
            return
        task = sched.task
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        sched.task = None

    async def _schedule_debounced_flush(self, loop_id: str) -> None:
        """Coalesce rapid stream ingests into one card-bind pass per debounce window."""
        if self._flush_debounce_s <= 0:
            state = self._buffers[loop_id]
            await self._flush_buffers_to_ledger(loop_id, state)
            return

        await self._cancel_debounced_flush(loop_id)
        debounce_s = self._effective_flush_debounce_s(loop_id)

        async def _debounced() -> None:
            try:
                await asyncio.sleep(debounce_s)
                state = self._buffers[loop_id]
                await self._flush_buffers_to_ledger(loop_id, state)
            except asyncio.CancelledError:
                raise
            finally:
                sched = self._flush_schedulers.get(loop_id)
                if sched is not None:
                    sched.task = None

        self._flush_schedulers[loop_id].task = asyncio.create_task(
            _debounced(),
            name=f"soothe-card-flush-{loop_id[:16]}",
        )

    def _effective_flush_debounce_s(self, loop_id: str) -> float:
        """Widen debounce when ingest backlog exceeds 80% capacity."""
        base = self._flush_debounce_s
        worker = self._ingest_workers.get(loop_id)
        if worker is None or worker.queue.maxsize <= 0:
            return base
        pending = worker.queue.qsize() + len(worker.overflow)
        if pending >= int(worker.queue.maxsize * 0.8):
            return min(base * 2.5, 1.0)
        return base

    @staticmethod
    def _ingest_message_wire(state: _BindingBuffers, msg_wire: dict[str, Any]) -> bool:
        from soothe.wire.codec import (
            flatten_enveloped_message_dict,
            messages_from_wire_dicts,
        )

        flat = flatten_enveloped_message_dict(msg_wire)
        chunk_pos = flat.get("chunk_position")
        if chunk_pos not in (None, "last"):
            return False
        try:
            msgs = messages_from_wire_dicts([flat])
        except Exception:
            logger.debug("Failed to parse stream message for card binding", exc_info=True)
            return False
        if not msgs:
            return False
        state.messages.extend(msgs)
        return True

    async def _flush_buffers_to_ledger(self, loop_id: str, state: _BindingBuffers) -> None:
        """Flush buffers to ledger using dedicated card-bind executor.

        Uses an isolated ThreadPoolExecutor instead of asyncio.to_thread to
        prevent contention with the general thread pool.

        Projects only the buffered (un-projected) message tail and appends
        create/update mutations when possible; falls back to `replace_with`
        only when cards disappear from the projection. After a successful
        flush the projected messages are compacted so the buffer (and the
        per-flush bind cost) stays bounded; stable card keys make a re-bind
        of retained messages idempotent in `align_cards_preserving_ids`.
        Broadcasts live `soothe.card.*` frames after a successful apply.
        """
        executor = _get_card_bind_executor()
        loop = asyncio.get_running_loop()

        cards = await loop.run_in_executor(
            executor,
            self._bind_cards,
            state.messages,
            state.log_events,
        )
        ledger = await self._open_ledger(loop_id)
        previous = ledger.snapshot()
        if not cards:
            if previous:
                # Binder produced nothing while cards exist — keep prior
                # projection (avoid wiping on transient empty binds).
                return
            return

        aligned, needs_replace = align_cards_preserving_ids(previous, cards)
        if needs_replace or not previous:
            mutations = cards_to_mutations(aligned, start_seq=1) if aligned else []
            if mutations or needs_replace:
                await ledger.replace_with(mutations)
                # Re-read assigned seqs from ledger snapshot for wire frames.
                wire_mutations = ledger.to_mutations_snapshot()
                await self._broadcast_card_mutations(loop_id, wire_mutations)
            self._compact_projected(state)
            return

        mutations = diff_card_snapshots(
            previous,
            aligned,
            start_seq=ledger.next_seq(),
        )
        if not mutations:
            self._compact_projected(state)
            return
        await ledger.append_many(mutations)
        await self._broadcast_card_mutations(loop_id, mutations)
        self._compact_projected(state)

    @staticmethod
    def _compact_projected(state: _BindingBuffers) -> None:
        """Drop messages already folded into the ledger projection.

        Retains any tail that still awaits a tool result so the next bind can
        match `ToolMessage` rows to their `AIMessage` (tool results are matched
        within a single conversion pass). Log events stay buffered: cognition
        cards are rebuilt from the full event list each flush and dedupe via
        their stable keys.
        """
        open_calls: dict[str, int] = {}  # call_id → index of the opening AIMessage
        for idx, msg in enumerate(state.messages):
            if isinstance(msg, AIMessage):
                for call in getattr(msg, "tool_calls", None) or []:
                    call_id = (
                        call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
                    )
                    if call_id and call_id not in open_calls:
                        open_calls[call_id] = idx
            elif isinstance(msg, ToolMessage):
                tool_call_id = getattr(msg, "tool_call_id", None)
                if isinstance(tool_call_id, str):
                    open_calls.pop(tool_call_id, None)
        if open_calls:
            del state.messages[: min(open_calls.values())]
        else:
            state.messages.clear()

    async def _broadcast_card_mutations(
        self,
        loop_id: str,
        mutations: list[Any],
    ) -> None:
        """Publish bound card frames to loop subscribers.

        Frames are wrapped as `event` / `mode=custom` so existing
        `iter_turn_chunks` clients deliver them (top-level `soothe.card.*` is
        skipped by that iterator). Zero subscribers is a no-op.
        """
        broadcast = getattr(self._daemon, "_broadcast", None)
        if broadcast is None or not mutations:
            return
        for mutation in mutations:
            op = getattr(mutation, "op", None)
            if op == "header":
                continue
            wire_type = _CARD_OP_TO_WIRE.get(str(op))
            if wire_type is None:
                continue
            frame = {
                "type": "event",
                "mode": "custom",
                "loop_id": loop_id,
                "data": {
                    "type": wire_type,
                    "seq": int(mutation.seq),
                    "card_id": str(mutation.card_id),
                    "kind": str(mutation.kind),
                    "data": dict(mutation.data or {}),
                },
            }
            try:
                await broadcast(frame)
            except Exception:
                logger.debug(
                    "Failed to broadcast %s for loop %s",
                    wire_type,
                    loop_id,
                    exc_info=True,
                )

    @staticmethod
    def _bind_cards(
        messages: list[Any],
        log_events: list[dict[str, Any]],
    ) -> list[MessageData]:
        cognition_replay: list[MessageData] = []
        if log_events:
            cognition_replay = card_binder.collect_cognition_card_replay(log_events)
        visible_messages = [
            message
            for message in messages
            if not card_binder.is_loop_internal_checkpoint_message(message)
        ]
        if visible_messages:
            return card_binder.convert_messages_to_data(
                visible_messages,
                cognition_card_replay=cognition_replay if cognition_replay else None,
            )
        if log_events:
            return card_binder.convert_loop_events_to_data(log_events)
        return []

    async def commit_goal_boundary(
        self,
        loop_id: str,
        *,
        goal_text: str,
        goal_completion: str,
        status: str = "completed",
        goal_id: str | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
        duration_ms: int = 0,
        tokens_used: int = 0,
        pending_follow_on: dict[str, Any] | None = None,
        follow_on_id: str | None = None,
    ) -> None:
        """Append the goal boundary marker that terminates the live segment.

        The marker carries the full goal completion text streamed to the
        client, so the report survives daemon restarts
        regardless of card-ingest lag. The write is a single synchronous
        ledger append (persist-before-apply).

        ``pending_follow_on`` carries a parked user-confirmed handoff (unified
        goal follow-on) — the boundary's status is ``handed_off`` and the
        client follow-up bar re-surfaces it on resume. ``follow_on_id`` on a
        continuation turn marks the boundary as the execution of the handoff
        minted by the origin goal.
        """
        from datetime import UTC, datetime

        from soothe.display.card_ledger import build_goal_boundary_mutation

        await self._drain_ingest(loop_id)
        ledger = await self.ensure_for_loop(loop_id)
        goal_index = len(ledger.boundaries)
        marker = build_goal_boundary_mutation(
            seq=ledger.next_seq(),
            goal_index=goal_index,
            goal_id=goal_id or "",
            goal_text=goal_text,
            status=status,
            goal_completion_text=goal_completion,
            started_at=started_at or "",
            completed_at=completed_at or datetime.now(UTC).isoformat(),
            duration_ms=duration_ms,
            tokens_used=tokens_used,
            pending_follow_on=pending_follow_on,
            follow_on_id=follow_on_id,
        )
        await ledger.append(marker)
        self._clear_boundary_buffers(loop_id)
        logger.info(
            "Committed goal boundary loop=%s goal_index=%d cards=%d status=%s",
            loop_id[:16],
            goal_index,
            ledger.card_count(),
            status,
        )

    async def close_parked_boundary(
        self,
        loop_id: str,
        *,
        goal_completion: str,
        status: str = "completed",
        goal_id: str | None = None,
        completed_at: str | None = None,
        duration_ms: int = 0,
        tokens_used: int = 0,
        pending_follow_on: dict[str, Any] | None = None,
        follow_on_id: str | None = None,
    ) -> bool:
        """Close the trailing clarification-parked boundary in place.

        A clarification-resume turn answers a pending question for the SAME
        goal — it must not open a ghost boundary whose goal text is the
        user's answer. Instead the parked `awaiting_clarification` marker
        is rewritten: original goal text kept, the resumed turn's completion
        folded onto it, durations and tokens summed, and the two card
        segments merged (one boundary per real goal).

        Returns True when the parked boundary was closed, False when the
        loop is not parked (no trailing boundary, or one that is not
        `awaiting_clarification`) — the caller falls back to the append
        path (orphan answers are converted to continuation goals upstream
        and never reach this call).
        """
        from datetime import UTC, datetime

        from soothe.display.card_ledger import build_goal_boundary_mutation

        await self._drain_ingest(loop_id)
        ledger = await self.ensure_for_loop(loop_id)
        boundaries = ledger.boundaries
        if not boundaries:
            return False
        last = boundaries[-1]
        last_data = last.data if isinstance(last.data, dict) else {}
        if str(last_data.get("status") or "") != "awaiting_clarification":
            return False

        marker = build_goal_boundary_mutation(
            seq=0,  # rewrite_last_boundary resequences
            goal_index=int(last_data.get("goal_index") or (len(boundaries) - 1)),
            goal_id=str(last_data.get("goal_id") or "") or (goal_id or ""),
            goal_text=str(last_data.get("goal_text") or "").strip(),
            status=status,
            goal_completion_text=goal_completion
            or str(last_data.get("goal_completion_text") or ""),
            started_at=str(last_data.get("started_at") or "").strip(),
            completed_at=completed_at or datetime.now(UTC).isoformat(),
            duration_ms=int(last_data.get("duration_ms") or 0) + duration_ms,
            tokens_used=int(last_data.get("tokens_used") or 0) + tokens_used,
            pending_follow_on=pending_follow_on,
            follow_on_id=follow_on_id,
        )
        await ledger.rewrite_last_boundary(marker)
        self._clear_boundary_buffers(loop_id)
        logger.info(
            "Closed parked goal boundary loop=%s goal_index=%d cards=%d status=%s "
            "(clarification resume)",
            loop_id[:16],
            marker.data.get("goal_index") or 0,
            ledger.card_count(),
            status,
        )
        return True

    def _clear_boundary_buffers(self, loop_id: str) -> None:
        """Drop straggler buffer entries after a boundary commit.

        They belong to the finished goal; the boundary marker's completion
        text already guarantees the report, so the next segment starts clean.
        """
        state = self._buffers.get(loop_id)
        if state is not None:
            state.messages.clear()
            state.log_events.clear()

    async def _drain_ingest(self, loop_id: str, *, timeout_s: float = 2.0) -> None:
        """Best-effort quiesce of the card ingest pipeline before a boundary.

        Bounded: stragglers that outlive the window bind into the next
        segment; the marker's completion text keeps the report durable
        either way.
        """
        from time import monotonic

        deadline = monotonic() + timeout_s
        while True:
            worker = self._ingest_workers.get(loop_id)
            pending = 0 if worker is None else worker.queue.qsize() + len(worker.overflow)
            if pending == 0:
                break
            if monotonic() >= deadline:
                logger.info(
                    "Card ingest not quiescent at goal boundary for loop %s (pending=%d)",
                    loop_id[:16],
                    pending,
                )
                break
            await asyncio.sleep(0.02)
        # The debounced flush would wait out its window; the boundary wants
        # the tail bound now, so cancel it and flush immediately.
        await self._cancel_debounced_flush(loop_id)
        state = self._buffers.get(loop_id)
        if state is not None and (state.messages or state.log_events):
            with contextlib.suppress(Exception):
                await self._flush_buffers_to_ledger(loop_id, state)

    async def fetch_loop_history(
        self,
        loop_id: str,
        *,
        loop_status: str | None = None,
    ) -> dict[str, Any]:
        """Return marker-segmented goal history plus the live card tail.

        Segments fold from the persisted mutation log at goal boundaries;
        each completed segment is read-repaired so its terminal card is the
        full goal completion report carried by the boundary marker.
        """
        from soothe.display.card_ledger import card_to_wire_dict

        ledger = await self.ensure_for_loop(loop_id)
        segments, live_cards = ledger.history_segments()

        goals: list[GoalDisplaySnapshot] = []
        for ordinal, (marker, segment_cards) in enumerate(segments):
            data = marker.data
            goal_text = str(data.get("goal_text") or "")
            completion = str(data.get("goal_completion_text") or "")
            status = str(data.get("status") or "completed")
            cards = fold_display_cards(segment_cards)
            cards = repair_goal_segment_cards(
                cards,
                goal_text=goal_text,
                goal_completion=completion,
                status=status,
                report_card_id=f"goal-report-{loop_id[:12]}-{ordinal}",
            )
            resolved_goal_id = str(data.get("goal_id") or "") or f"{loop_id}_goal_{ordinal}"
            goals.append(
                GoalDisplaySnapshot(
                    goal_id=resolved_goal_id,
                    goal_index=ordinal,
                    goal_text=goal_text,
                    status=status,
                    started_at=str(data.get("started_at") or ""),
                    completed_at=str(data.get("completed_at") or "") or None,
                    duration_ms=int(data.get("duration_ms") or 0),
                    tokens_used=int(data.get("tokens_used") or 0),
                    plan_summary=None,
                    step_outcomes=[],
                    goal_completion=completion,
                    display_cards=cards,
                    card_count=len(cards),
                )
            )

        live_cards = fold_display_cards(live_cards)
        live_goal_index: int | None = None
        if live_cards and (loop_status or "").strip().lower() == "running":
            live_goal_index = len(goals)

        groups: list[tuple[list[MessageData], bool]] = [
            (goal.display_cards, False) for goal in goals
        ]
        groups.append((live_cards, True))
        reconciled = await reconcile_step_card_groups(self._daemon, loop_id, groups)
        for goal, cards in zip(goals, reconciled[:-1], strict=True):
            goal.display_cards = cards
        live_cards = reconciled[-1]

        return {
            "loop_id": loop_id,
            "goals": [g.to_wire_dict() for g in goals],
            "live_cards": [card_to_wire_dict(c) for c in live_cards],
            "live_goal_index": live_goal_index,
            "success": True,
        }

    async def replay_to_client(
        self,
        loop_id: str,
        send_fn: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> int:
        """Stream reconciled cards as `replay.begin` → `created` × N → `replay.end`."""
        ledger = await self.ensure_for_loop(loop_id)
        if ledger.card_count() == 0:
            return await self._emit_empty_replay(loop_id, send_fn)
        return await self._emit_replay_from_ledger(loop_id, ledger, send_fn)

    async def _emit_empty_replay(
        self,
        loop_id: str,
        send_fn: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> int:
        await send_fn(
            {
                "type": CARD_REPLAY_BEGIN,
                "loop_id": loop_id,
                "total_cards": 0,
                "latest_seq": 0,
            }
        )
        await send_fn(
            {
                "type": CARD_REPLAY_END,
                "loop_id": loop_id,
                "latest_seq": 0,
                "card_count": 0,
            }
        )
        return 0

    async def _emit_replay_from_ledger(
        self,
        loop_id: str,
        ledger: LoopCardLedger,
        send_fn: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> int:
        async with ledger.lock():
            cards = ledger.snapshot()
        [replayed_cards] = await reconcile_step_card_groups(
            self._daemon,
            loop_id,
            [(cards, True)],
        )
        mutations = ledger.to_mutations_snapshot(replayed_cards)
        total = len(mutations)
        latest_seq = mutations[-1].seq if mutations else 0

        await send_fn(
            {
                "type": CARD_REPLAY_BEGIN,
                "loop_id": loop_id,
                "total_cards": total,
                "latest_seq": latest_seq,
            }
        )
        for mutation in mutations:
            await send_fn(
                {
                    "type": CARD_CREATED,
                    "loop_id": loop_id,
                    "seq": mutation.seq,
                    "card_id": mutation.card_id,
                    "kind": mutation.kind,
                    "data": mutation.data,
                }
            )
        await send_fn(
            {
                "type": CARD_REPLAY_END,
                "loop_id": loop_id,
                "latest_seq": latest_seq,
                "card_count": total,
            }
        )
        return total


__all__ = [
    "LoopCardManager",
    "get_card_ingest_overflow_metrics",
    "reset_card_ingest_overflow_metrics",
]
