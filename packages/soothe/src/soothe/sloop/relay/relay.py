"""LoopRelay — the single typed bridge between StrangeLoop and CoreAgent graphs.

Owns the interrupt → park → resume lifecycle for one StrangeLoop run: capture
from a `GraphInterrupt`, origin-aware routing, `Command(resume=...)` building
(live `interrupt()` or orphan goto), per-thread resume locking, stale-head
detection, and projection of inbox + scratch to the `relay_state` channel so
state survives worker restarts.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from soothe.sloop.relay.channel import (
    build_relay_state_update,
    checkpoint_inbox_iids,
    hydrate_inbox,
    hydrate_scratch_from_relay_state,
)
from soothe.sloop.relay.errors import (
    RelayCaptureError,
    RelayConcurrentResumeError,
    RelayResumeMismatchError,
    RelayStaleInterruptError,
)
from soothe.sloop.relay.events import (
    RELAY_CAPTURED,
    RELAY_RECOVERED,
    RELAY_RESUME_COMMAND_BUILT,
    RELAY_STALE_INTERRUPT_SKIPPED,
)
from soothe.sloop.relay.inbox import RelayInbox
from soothe.sloop.relay.outbox import build_clarification_resume_payload
from soothe.sloop.relay.router import (
    PauseMode,
    pause_mode_for_origin,
    resume_node_for_clarification_origin,
)
from soothe.sloop.relay.snapshot import (
    snapshot_has_resumable_interrupt,
    snapshot_has_unanswered_pending,
)
from soothe.sloop.relay.ticket import ResumeTicket

if TYPE_CHECKING:
    from langgraph.errors import GraphInterrupt

    from soothe.sloop.clarification.detector import ClarificationDetector
    from soothe.sloop.clarification.protocol import (
        ClarificationAnswer,
        ClarificationRequest,
        LoopStateView,
    )
    from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch
    from soothe.sloop.relay.inbox import RelayInboxEntry

logger = logging.getLogger(__name__)


@dataclass
class CaptureOutcome:
    """Result of `LoopRelay.capture_interrupt`.

    Attributes:
        halt_step: When True, the originating step halts and the graph routes
            to `AWAIT_USER`.
        channel_update: `{"relay_state": {...}}` for the node to return so the
            inbox + scratch survive the park.
        error: Non-None when capture failed; the caller routes to `FINALIZE`.
    """

    halt_step: bool
    channel_update: dict[str, Any] = field(default_factory=dict)
    error: RelayCaptureError | None = None


@dataclass
class RouteDecision:
    """Where the loop graph goes after a capture or on resume.

    Attributes:
        resume_node: Station name (`EXECUTE` / `PLAN_REVIEW`), or `None` for
            host-only origins.
        pause_mode: `interactive` (LangGraph `interrupt()`) or `hard_defer`
            (CE park + out-of-band resume).
    """

    resume_node: str | None
    pause_mode: PauseMode


@dataclass
class RelaySnapshot:
    """Serializable view of relay state for diagnostics and stale-check."""

    inbox_len: int
    active_origin: str | None
    head_ticket_id: str | None
    audit_len: int


@dataclass(frozen=True, slots=True)
class ConsumedAnswer:
    """One consumed inbox entry with its parsed answer (batch resume).

    Carries the full `RelayInboxEntry` — not a `(request, answer, ticket)`
    triple — so `rollback_consume` can re-enqueue the entry byte-for-byte:
    `step_id` / `goal_id` live on the entry, not on the ticket (planner-ask
    tickets are threadless and step-less by design), and a rollback that
    rebuilt from the triple alone would drop them.
    """

    entry: RelayInboxEntry
    answer: ClarificationAnswer

    @property
    def request(self) -> ClarificationRequest:
        return self.entry.request

    @property
    def resume_ticket(self) -> ResumeTicket:
        return self.entry.resume_ticket

    @property
    def step_id(self) -> str | None:
        return self.entry.step_id

    @property
    def goal_id(self) -> str | None:
        return self.entry.goal_id


def _extract_interrupts_from_graph_interrupt(exc: GraphInterrupt) -> dict[str, Any]:
    """Extract the `{interrupt_id: payload}` mapping from a `GraphInterrupt`.

    LangGraph stores pending interrupts on `exc.args[0]` as a list of objects
    with `.id` and `.value`. Returns `{}` when the exception shape is
    unexpected (defensive).
    """
    args = getattr(exc, "args", None) or ()
    if not args:
        return {}
    raw = args[0]
    if isinstance(raw, Mapping):
        return dict(raw)
    result: dict[str, Any] = {}
    if isinstance(raw, (list, tuple)):
        for item in raw:
            iid = getattr(item, "id", None) or ""
            value = getattr(item, "value", None)
            if iid and value is not None:
                result[str(iid)] = value
    return result


def _inbox_matches_checkpoint(
    relay_state: Mapping[str, Any] | None,
    inbox: RelayInbox,
    current_goal_id: str | None,
) -> bool:
    """True when the in-memory inbox already reflects the checkpoint.

    Compares against `checkpoint_inbox_iids` — the exact filter + parse the
    hydration walks — so a resume turn's repeated node entries don't rebuild
    — and re-enqueue — the same parked interrupt, and the guard can never
    drift from the rebuild it mirrors. Returns ``False`` when a rebuild is
    needed (fresh worker, stale-goal entries, or a changed checkpoint).
    """
    ckpt_iids = checkpoint_inbox_iids(relay_state, current_goal_id=current_goal_id)
    if ckpt_iids is None:
        return len(inbox) == 0
    current_iids = [entry.request.origin_interrupt_id for entry in inbox]
    return current_iids == ckpt_iids


class LoopRelay:
    """Single typed bridge between the StrangeLoop and CoreAgent graphs.

    Owns the full interrupt → park → resume lifecycle for one StrangeLoop run.
    Reentrant across worker exits: all state is projected to the `relay_state`
    channel before parking and rehydrated on resume.

    Example:
        relay = LoopRelay(loop_id="loop-1", emit=emit)
        outcome = await relay.capture_interrupt(exc=gi, origin="execute", ...)
        if outcome.halt_step:
            node_returns = outcome.channel_update  # route to AWAIT_USER
    """

    def __init__(
        self,
        *,
        loop_id: str,
        emit: Callable[[str, Any], Awaitable[None]],
        inbox: RelayInbox | None = None,
        goal_id: str | None = None,
    ) -> None:
        """Initialize relay with loop id, emit callback, and optional inbox.

        ``goal_id`` tags every projection this relay writes (inbox entries and
        the scratch sub-dict) with the owning goal from the start. Without it
        the first park of a goal run — before any goal-tagged hydration ran —
        would project an untagged scratch that the resume-side goal filter
        then drops as "another goal's" (construction is the only reliable
        place to learn the id: hydration only runs when ``relay_state`` is
        already a dict).
        """
        self._loop_id = loop_id
        self._emit = emit
        self._inbox: RelayInbox = inbox if inbox is not None else RelayInbox()
        self._active_origin: str | None = None
        self._audit: list[dict[str, Any]] = []
        self._locks: dict[str, asyncio.Lock] = {}
        self._parked_head_ticket_id: str | None = None
        self._current_goal_id = goal_id

    @property
    def inbox(self) -> RelayInbox:
        """The in-memory inbox (mirrored to the `relay_state` channel)."""
        return self._inbox

    @property
    def active_origin(self) -> str | None:
        """Origin of the current head, or the last captured origin when empty.

        The queued head is the authority while any entry waits; the
        remembered `_active_origin` (set at capture, restored on hydrate)
        only answers once the queue drains — it is the "last known origin",
        not a parallel source of truth.
        """
        if self._inbox.head is not None:
            return self._inbox.head.origin_node
        return self._active_origin

    def _project(
        self,
        scratch: LoopPhaseScratch | None = None,
        *,
        answers: list[dict[str, Any]] | None = None,
        mark_parked_head: bool = False,
        origin: str | None = None,
    ) -> dict[str, Any]:
        """Project inbox + scratch (± answer records) to the `relay_state` channel.

        Single projection shape for every projecting site — capture, answer
        recording, answer clearing, and the pre-park projection. `origin`
        overrides the `active_origin` property for one write (capture passes
        the just-captured origin; every other site reads head-first).
        """
        update = build_relay_state_update(
            inbox=self._inbox,
            scratch=scratch,
            active_origin=self.active_origin if origin is None else origin,
            answers=answers,
            audit=self._audit,
            goal_id=self._current_goal_id,
        )
        if mark_parked_head:
            head = self._inbox.peek()
            self._parked_head_ticket_id = head.resume_ticket.thread_id if head else None
            update["relay_state"]["parked_head_ticket_id"] = self._parked_head_ticket_id
        return update

    # ------------------------------------------------------------------
    # Capture (CoreAgent → StrangeLoop)
    # ------------------------------------------------------------------

    async def capture_interrupt(
        self,
        *,
        exc: GraphInterrupt,
        origin: str,
        ticket: ResumeTicket,
        step_id: str | None,
        detector: ClarificationDetector,
        loop_state_view: LoopStateView,
        scratch: LoopPhaseScratch | None = None,
    ) -> CaptureOutcome:
        """Catch a `GraphInterrupt` from a CoreAgent stream and enqueue it.

        Parses the interrupt, classifies via the detector, enqueues the
        resulting `ClarificationRequest`, projects inbox + scratch to the
        `relay_state` channel, emits `RELAY_CAPTURED`, and returns a
        `CaptureOutcome` telling the caller to halt and route to `AWAIT_USER`.
        On a malformed interrupt, returns `error` so the caller routes to
        `FINALIZE`.
        """
        try:
            interrupts = _extract_interrupts_from_graph_interrupt(exc)
        except Exception as exc_parse:  # noqa: BLE001
            err = RelayCaptureError(
                f"failed to parse GraphInterrupt: {exc_parse}",
                origin=origin,
                ticket_id=ticket.thread_id,
            )
            self._audit.append(self._audit_entry("capture_failed", origin, ticket))
            return CaptureOutcome(halt_step=False, error=err)

        captured = None
        for interrupt_id, value in interrupts.items():
            request = detector.detect(
                value,
                interrupt_id=interrupt_id,
                loop_state=loop_state_view,
                origin_node=origin,  # type: ignore[arg-type]
            )
            if request is not None:
                captured = request
                break

        if captured is None:
            self._audit.append(self._audit_entry("capture_empty", origin, ticket))
            return CaptureOutcome(halt_step=False)

        self._inbox.enqueue(
            captured,
            resume_ticket=ticket,
            step_id=step_id,
            goal_id=getattr(loop_state_view, "goal_id", None),
        )
        self._active_origin = captured.origin_node
        self._audit.append(self._audit_entry("captured", captured.origin_node, ticket))

        channel_update = self._project(scratch, origin=self._active_origin)
        await self._emit(
            RELAY_CAPTURED,
            {
                "loop_id": self._loop_id,
                "origin": captured.origin_node,
                "interrupt_id": captured.origin_interrupt_id[:16],
                "step_id": step_id,
                "thread_id": ticket.thread_id,
                "queue_len": len(self._inbox),
            },
        )
        return CaptureOutcome(halt_step=True, channel_update=channel_update)

    # ------------------------------------------------------------------
    # Route
    # ------------------------------------------------------------------

    def route_captured(self) -> RouteDecision:
        """Decide where the loop graph goes after a capture.

        Reads the head's origin and returns the resume station + pause mode.
        Returns a no-op decision (`resume_node=None`) when the inbox is empty.
        """
        head = self._inbox.head
        if head is None:
            return RouteDecision(resume_node=None, pause_mode="hard_defer")
        return RouteDecision(
            resume_node=resume_node_for_clarification_origin(head.origin_node),
            pause_mode=pause_mode_for_origin(head.origin_node),
        )

    # ------------------------------------------------------------------
    # Resume (StrangeLoop → CoreAgent)
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def resume_slot(self, ticket_id: str):
        """Acquire the per-thread resume slot for a fork thread.

        Serializes resume per `ticket.thread_id` so two parallel step threads
        cannot race the same CoreAgent fork; parallel across threads. Raises
        `RelayConcurrentResumeError` only on reentrancy within the same task.
        """
        lock = self._locks.get(ticket_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[ticket_id] = lock
        if lock.locked() and asyncio.current_task() in getattr(lock, "_waiters_cancelled", set()):
            raise RelayConcurrentResumeError(
                "reentrant resume on the same task",
                ticket_id=ticket_id,
            )
        async with lock:
            yield

    async def build_resume_command(
        self,
        *,
        answers: list[str],
        snapshot: Any,
        relay_state: Mapping[str, Any] | None,
    ) -> Any | None:
        """Build the StrangeLoop-level `Command` to resume a parked clarification.

        - Live `interrupt()`: returns `Command(resume={"answers": [...]})`.
        - Orphaned (no live interrupt after a worker crash): looks up the
          origin from `relay_state` and returns
          `Command(update={...answer...}, goto=resume_node)`.
        - No pending: returns `None` (defensive against a stale resume flag).

        Raises `RelayStaleInterruptError` if the live head drifted from the
        ticket persisted at park time; the caller catches it, emits
        `RELAY_STALE_INTERRUPT_SKIPPED`, and routes to `DISPATCH`.
        """
        from soothe.sloop.clarification.protocol import (
            ClarificationAnswer,
            answer_to_state,
        )
        from soothe.sloop.relay._adapter import (
            build_live_interrupt_resume_command,
            build_orphan_goto_command,
        )

        if not snapshot_has_unanswered_pending(snapshot):
            logger.info("[relay] no unanswered pending in snapshot; no resume command")
            return None

        self._check_stale_head(relay_state)

        if snapshot_has_resumable_interrupt(snapshot):
            cmd = build_live_interrupt_resume_command(answers)
            await self._emit(
                RELAY_RESUME_COMMAND_BUILT,
                {"loop_id": self._loop_id, "shape": "live_interrupt", "answers": len(answers)},
            )
            return cmd

        origin = self._origin_from_relay_state(relay_state)
        goto = resume_node_for_clarification_origin(origin)
        if goto is None:
            logger.error(
                "[relay] orphaned pending without a safe resume station (loop=%s origin=%s)",
                self._loop_id,
                origin,
            )
            return None
        answer_state = answer_to_state(ClarificationAnswer(answers=tuple(answers), source="human"))
        cmd = build_orphan_goto_command(
            answer_state=answer_state,
            goto=goto,
            relay_state=relay_state,
        )
        await self._emit(
            RELAY_RESUME_COMMAND_BUILT,
            {
                "loop_id": self._loop_id,
                "shape": "orphan_goto",
                "origin": origin,
                "goto": goto,
            },
        )
        return cmd

    def build_core_agent_resume_payload(
        self,
        *,
        request: ClarificationRequest,
        answer: ClarificationAnswer,
    ) -> dict[str, Any]:
        """Build the CoreAgent-level `Command(resume=...)` payload.

        Delegates to `outbox.build_clarification_resume_payload`. Raises
        `RelayResumeMismatchError` when the answer is empty for a non-
        tool-approval origin.
        """
        if not answer.answers and request.origin_node != "tool_approval":
            raise RelayResumeMismatchError(
                "empty answer for non-tool-approval origin",
                origin=request.origin_node,
            )
        return build_clarification_resume_payload(request, answer)

    def _check_stale_head(self, relay_state: Mapping[str, Any] | None) -> None:
        """Raise `RelayStaleInterruptError` if the live head drifted from park time."""
        if not isinstance(relay_state, Mapping):
            return
        parked_id = relay_state.get("parked_head_ticket_id")
        live_head = self._inbox.peek()
        live_id = live_head.resume_ticket.thread_id if live_head else None
        if parked_id and live_id and parked_id != live_id:
            raise RelayStaleInterruptError(
                f"head drifted: parked={parked_id[:16]} live={live_id[:16]}",
                ticket_id=live_id,
            )

    def _origin_from_relay_state(self, relay_state: Mapping[str, Any] | None) -> str | None:
        """Read the active origin from `relay_state` (or its inbox head)."""
        if not isinstance(relay_state, Mapping):
            return None
        origin = relay_state.get("active_origin")
        if origin:
            return str(origin)
        inbox = relay_state.get("inbox")
        if isinstance(inbox, list) and inbox:
            head = inbox[0]
            if isinstance(head, Mapping):
                request = head.get("request")
                if isinstance(request, Mapping):
                    return request.get("origin_node")
        return None

    # ------------------------------------------------------------------
    # Answer lifecycle (await_user + origin node)
    # ------------------------------------------------------------------

    def record_answers(
        self,
        pairs: list[tuple[ClarificationRequest, ClarificationAnswer]],
        *,
        scratch: LoopPhaseScratch | None = None,
    ) -> dict[str, Any]:
        """Record answered requests onto the relay state (called by `await_user`).

        `pairs` is the head request plus any consecutive same-thread followers
        resolved statically in the same visit (batch resume). Returns
        `{"relay_state": {..., "answers": [...]}}` for the node to return. The
        origin node consumes the answers via `consume_answer_batch` and
        dequeues the entries after the CoreAgent resume succeeds.
        """
        from soothe.sloop.clarification.protocol import answer_to_state

        ticket_by_iid = {
            entry.request.origin_interrupt_id: entry.resume_ticket for entry in self._inbox
        }
        answers = [
            {
                "interrupt_id": request.origin_interrupt_id,
                "answer": answer_to_state(answer),
            }
            for request, answer in pairs
        ]
        for request, _answer in pairs:
            self._audit.append(
                self._audit_entry(
                    "answered",
                    request.origin_node,
                    ticket_by_iid.get(request.origin_interrupt_id),
                )
            )
        return self._project(scratch, answers=answers)

    def consume_answer_batch(
        self,
        relay_state: Mapping[str, Any] | None,
    ) -> list[ConsumedAnswer] | None:
        """Pop the head plus its answered same-thread prefix for a batch resume.

        Called by the origin node (`execute` / `plan_review`) after the policy
        answered. Dequeues the maximal consecutive prefix of entries that
        share the head's `resume_ticket.thread_id` and have a recorded answer;
        a same-thread entry without an answer stops the batch (it stays queued
        for its own turn — FIFO fairness). Returns the consumed entries with
        their parsed answers (see `ConsumedAnswer` — the full entry travels so
        a rollback is lossless), or `None` when the inbox/answers are empty.
        """
        from soothe.sloop.clarification.protocol import answer_from_state
        from soothe.sloop.relay.channel import recorded_answers

        head_entry = self._inbox.peek()
        if head_entry is None:
            return None
        head_iid = head_entry.request.origin_interrupt_id
        answer_by_iid: dict[str, Any] = {}
        for record in recorded_answers(relay_state):
            # The orphan-goto recovery writes an empty interrupt id — it
            # answers the head entry.
            iid = str(record.get("interrupt_id") or "") or head_iid
            answer_by_iid[iid] = record.get("answer")
        if not answer_by_iid:
            return None
        head_thread = head_entry.resume_ticket.thread_id
        if not head_thread:
            # Threadless entries (planner-ask) never batch — no CoreAgent
            # fork to resume.
            entries = [head_entry]
        else:
            entries = list(self._inbox)

        consumed: list[ConsumedAnswer] = []
        for entry in entries:
            if entry.resume_ticket.thread_id != head_thread:
                break
            answer_state = answer_by_iid.get(entry.request.origin_interrupt_id)
            if not isinstance(answer_state, Mapping):
                break
            try:
                answer = answer_from_state(answer_state)
            except ValueError:
                logger.exception("[relay] malformed answer state on consume")
                break
            self._inbox.dequeue()
            self._audit.append(
                self._audit_entry("consumed", entry.request.origin_node, entry.resume_ticket)
            )
            consumed.append(ConsumedAnswer(entry=entry, answer=answer))
        return consumed or None

    def rollback_consume(
        self,
        consumed: list[ConsumedAnswer],
    ) -> None:
        """Re-enqueue entries dequeued by ``consume_answer_batch`` (parse failure).

        Inserts the FULL entries at the inbox head in original order so a
        downstream ``ValueError`` / ``TypeError`` during state parsing in the
        caller does not permanently lose the user's answer. `ConsumedAnswer`
        carries the entry itself — `step_id` / `goal_id` live on the entry,
        not on the ticket, and must survive the rollback byte-for-byte.
        """
        for consumed_answer in reversed(consumed):
            self._inbox.re_enqueue(consumed_answer.entry)
            self._audit.append(
                self._audit_entry(
                    "rollback",
                    consumed_answer.request.origin_node,
                    consumed_answer.resume_ticket,
                )
            )

    def clear_answers(self, *, scratch: LoopPhaseScratch | None = None) -> dict[str, Any]:
        """Clear the answer records and project the dequeued inbox (origin node, post-resume)."""
        return self._project(scratch)

    # ------------------------------------------------------------------
    # Reentrancy — project to channels before park, hydrate on resume
    # ------------------------------------------------------------------

    def project_to_channels(
        self,
        *,
        scratch: LoopPhaseScratch | None = None,
        mark_parked_head: bool = False,
    ) -> dict[str, Any]:
        """Project inbox + scratch into the `relay_state` channel before parking.

        When `mark_parked_head` is True (before a hard-defer / interactive
        pause), stashes the head ticket id so a stale resume is detectable
        after a worker crash + re-dispatch.
        """
        return self._project(scratch, mark_parked_head=mark_parked_head)

    def hydrate_from_channels(
        self,
        relay_state: Mapping[str, Any] | None,
        scratch: LoopPhaseScratch | None = None,
        *,
        current_goal_id: str | None = None,
    ) -> None:
        """Rebuild the inbox + scratch from the `relay_state` channel on a fresh worker.

        Called at turn start (`node_execute` / `node_await_clarification`) so a
        fresh `ainvoke` reconstructs inbox and scratch from the checkpoint.
        Idempotent — skips the inbox rebuild when the in-memory inbox already
        matches the checkpoint (same interrupt-id sequence, post goal filter).

        A resume turn re-enters several graph nodes, each calling hydrate;
        without this guard the same parked interrupt is re-enqueued on every
        entry, re-processing the request before the origin node dequeues it.

        When ``current_goal_id`` is provided, stale entries belonging to a
        *different* (cancelled) goal are filtered out during inbox hydration,
        preventing the cancelled goal's clarification interrupts from leaking
        into the new goal. The same boundary applies to the scratch projection
        so a new goal cannot inherit the previous goal's plan draft or handoff.
        """
        if current_goal_id is not None:
            self._current_goal_id = current_goal_id
        if not _inbox_matches_checkpoint(relay_state, self._inbox, current_goal_id):
            self._inbox = hydrate_inbox(relay_state, current_goal_id=current_goal_id)
        if isinstance(relay_state, Mapping):
            parked = relay_state.get("parked_head_ticket_id")
            if parked:
                self._parked_head_ticket_id = str(parked)
            self._audit = list(relay_state.get("audit") or [])
            self._active_origin = self._origin_from_relay_state(relay_state)
        if scratch is not None:
            hydrate_scratch_from_relay_state(
                scratch, relay_state, current_goal_id=self._current_goal_id
            )

    def snapshot(self, relay_state: Mapping[str, Any] | None = None) -> RelaySnapshot:
        """Return a serializable view for diagnostics and stale-check."""
        head = self._inbox.peek()
        return RelaySnapshot(
            inbox_len=len(self._inbox),
            active_origin=self.active_origin,
            head_ticket_id=head.resume_ticket.thread_id if head else None,
            audit_len=len(self._audit),
        )

    # ------------------------------------------------------------------
    # Event helpers for await_user integration
    # ------------------------------------------------------------------

    async def emit_recovered(self, *, reason: str, origin: str | None = None) -> None:
        """Emit a relay-recovered event with reason and optional origin."""
        await self._emit(
            RELAY_RECOVERED,
            {"loop_id": self._loop_id, "reason": reason, "origin": origin},
        )

    async def emit_stale_skipped(self, *, ticket_id: str) -> None:
        """Emit a stale-interrupt-skipped event for the given ticket id."""
        await self._emit(
            RELAY_STALE_INTERRUPT_SKIPPED,
            {"loop_id": self._loop_id, "ticket_id": ticket_id},
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _audit_entry(
        self,
        event: str,
        origin: str | None,
        ticket: ResumeTicket | None,
    ) -> dict[str, Any]:
        return {
            "ts": time.time(),
            "event": event,
            "origin": origin,
            "ticket_id": ticket.thread_id if ticket else None,
            "loop_id": self._loop_id,
        }


__all__ = [
    "CaptureOutcome",
    "ConsumedAnswer",
    "LoopRelay",
    "RelaySnapshot",
    "RouteDecision",
]
