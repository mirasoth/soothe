"""Per-loop FIFO inbox for clarification requests captured during CoreAgent streams.

Provides `RelayInbox` and `RelayInboxEntry`. Never drops interrupts: every
`ask_user` / `tool_approval` interrupt from every step enters via `enqueue`.
The originating step halts (its CoreAgent thread is checkpointed with the
pending LangGraph interrupt) and resumes via `Command(resume=...)` when its
entry reaches the head and is answered. One exception: an unanswered
duplicate for the same step with the same structural question signature is
suppressed at enqueue so a re-dispatched step cannot stack a second ticket
for a question already queued (loop 7e4b: `a904` stacked behind `33cb`).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from soothe.sloop.clarification.protocol import ClarificationRequest
    from soothe.sloop.relay.ticket import ResumeTicket

logger = logging.getLogger(__name__)


def _question_signature(request: ClarificationRequest) -> tuple | None:
    """Structural signature for duplicate suppression.

    Compares origin, whitespace-normalized question texts, and the
    tool-approval action requests (name + args) — no keyword heuristics.
    Returns `None` when there is nothing to compare (no questions).
    """
    questions = tuple(" ".join(str(q).split()) for q in (request.questions or ()))
    if not questions:
        return None
    actions: tuple[tuple[str, str], ...] = ()
    metadata = getattr(request, "metadata", None)
    if isinstance(metadata, dict):
        requests = [ar for ar in (metadata.get("action_requests") or []) if isinstance(ar, dict)]
        actions = tuple(
            (
                str(ar.get("name") or ""),
                json.dumps(ar.get("args") or {}, sort_keys=True, ensure_ascii=False),
            )
            for ar in requests
        )
    return (str(request.origin_node or ""), questions, actions)


@dataclass
class RelayInboxEntry:
    """One captured clarification request plus its resume ticket."""

    request: ClarificationRequest
    resume_ticket: ResumeTicket
    step_id: str | None = None
    goal_id: str | None = None
    """Goal that captured this entry. Used to filter stale entries from a
    cancelled prior goal when a new goal hydrates the inbox."""


@dataclass
class RelayInbox:
    """Per-loop FIFO queue of captured clarification requests."""

    _entries: list[RelayInboxEntry] = field(default_factory=list)

    def enqueue(
        self,
        request: ClarificationRequest,
        *,
        resume_ticket: ResumeTicket,
        step_id: str | None = None,
        goal_id: str | None = None,
    ) -> None:
        """Add a clarification request to the back of the queue.

        Suppress an unanswered duplicate for the same step with the same
        structural question signature — a re-dispatched step must not
        stack a second ticket for a question already queued. The step still
        parks on its existing entry; a genuinely new question (different
        text / options / action args) enqueues FIFO as before.
        """
        if step_id and self._has_same_question_queued(request, step_id=step_id):
            logger.info(
                "[RelayInbox] duplicate suppressed interrupt_id=%s step_id=%s "
                "goal_id=%s queue_len=%d (identical question already queued)",
                request.origin_interrupt_id[:16],
                step_id,
                (goal_id or "")[:16],
                len(self._entries),
            )
            return
        self._entries.append(
            RelayInboxEntry(
                request=request,
                resume_ticket=resume_ticket,
                step_id=step_id,
                goal_id=goal_id,
            )
        )
        logger.info(
            "[RelayInbox] enqueued interrupt_id=%s step_id=%s goal_id=%s queue_len=%d",
            request.origin_interrupt_id[:16],
            step_id,
            (goal_id or "")[:16],
            len(self._entries),
        )

    def _has_same_question_queued(
        self,
        request: ClarificationRequest,
        *,
        step_id: str,
    ) -> bool:
        """True when an entry for `step_id` with the same question signature waits."""
        signature = _question_signature(request)
        if signature is None:
            return False
        for entry in self._entries:
            if entry.step_id != step_id:
                continue
            if _question_signature(entry.request) == signature:
                return True
        return False

    @staticmethod
    def _entry_owner(entry: RelayInboxEntry) -> str | None:
        """Owning step of an entry: the queue-level id, else the ticket's."""
        return entry.step_id or getattr(entry.resume_ticket, "step_id", None)

    def has_pending_ticket(self, step_id: str | None) -> bool:
        """True when `step_id` still has an unanswered entry queued."""
        if not step_id:
            return False
        return any(self._entry_owner(entry) == step_id for entry in self._entries)

    def pending_step_ids(self, *, exclude: str | None = None) -> set[str]:
        """Steps with an unanswered entry, minus `exclude` (the consumed owner).

        Single source for the pause/resume routing: the station derives its
        wave's blocked set and the executor's defense-in-depth fallback from
        this, never from the shared head.
        """
        owners = {owner for owner in (self._entry_owner(entry) for entry in self._entries) if owner}
        if exclude is not None:
            owners.discard(exclude)
        return owners

    def peek(self) -> RelayInboxEntry | None:
        """Return the head entry without removing it."""
        return self._entries[0] if self._entries else None

    def dequeue(self) -> RelayInboxEntry | None:
        """Remove and return the head entry (after it has been answered)."""
        if not self._entries:
            return None
        entry = self._entries.pop(0)
        logger.info(
            "[RelayInbox] dequeued interrupt_id=%s queue_len=%d",
            entry.request.origin_interrupt_id[:16],
            len(self._entries),
        )
        return entry

    def re_enqueue(self, entry: RelayInboxEntry) -> None:
        """Re-insert an entry at the head (rollback after a failed consume).

        When ``consume_answer_batch`` dequeued entries but the caller's
        downstream parsing failed, this restores FIFO order so the answer
        is not lost. The entry is inserted at index 0, ahead of any
        remaining entries.
        """
        self._entries.insert(0, entry)

    def append_hydrated(self, entry: RelayInboxEntry) -> None:
        """Append a checkpoint-restored entry verbatim (faithful rebuild).

        Bypasses the new-capture duplicate suppression in `enqueue`: channel
        hydration reconstructs what the checkpoint says was queued, it does
        not decide whether a queued duplicate was legitimate — a pre-guard
        checkpoint may hold a pair that must survive the rebuild byte-for-byte.
        """
        self._entries.append(entry)
        logger.info(
            "[RelayInbox] re-enqueued interrupt_id=%s queue_len=%d",
            entry.request.origin_interrupt_id[:16],
            len(self._entries),
        )

    def clear(self) -> None:
        """Drop all entries. Called on goal cancellation so stale interrupts
        from the cancelled goal do not leak into a newly submitted goal."""
        dropped = len(self._entries)
        self._entries.clear()
        if dropped:
            logger.info(
                "[RelayInbox] cleared %d stale entries on goal boundary",
                dropped,
            )

    def drop_for_goal(self, goal_id: str | None) -> int:
        """Remove entries whose `goal_id` matches (or all when `goal_id` is None).

        Returns the number of entries dropped. Used during hydration to filter
        stale interrupts from a cancelled prior goal before the new goal sees them.
        """
        if goal_id is None:
            n = len(self._entries)
            self.clear()
            return n
        before = len(self._entries)
        self._entries = [e for e in self._entries if e.goal_id != goal_id]
        dropped = before - len(self._entries)
        if dropped:
            logger.info(
                "[RelayInbox] dropped %d stale entries for goal_id=%s",
                dropped,
                goal_id[:16],
            )
        return dropped

    def drop(self, entry: RelayInboxEntry) -> bool:
        """Remove a specific entry (identity match). Returns True when removed.

        Used by checkpoint reconciliation to evict entries whose interrupt no
        longer exists on the CoreAgent thread.
        """
        for idx, candidate in enumerate(self._entries):
            if candidate is entry:
                del self._entries[idx]
                logger.info(
                    "[RelayInbox] dropped stale entry interrupt_id=%s queue_len=%d",
                    entry.request.origin_interrupt_id[:16],
                    len(self._entries),
                )
                return True
        return False

    @property
    def head(self) -> ClarificationRequest | None:
        """The head clarification request, or `None` if empty."""
        return self.peek().request if self._entries else None

    @property
    def head_ticket(self) -> ResumeTicket | None:
        """Resume ticket for the head entry, or `None` if empty."""
        return self.peek().resume_ticket if self._entries else None

    def __len__(self) -> int:
        return len(self._entries)

    def __bool__(self) -> bool:
        return bool(self._entries)

    def __iter__(self):
        """Iterate entries in FIFO order (for projection / diagnostics)."""
        return iter(list(self._entries))


__all__ = [
    "RelayInbox",
    "RelayInboxEntry",
]
