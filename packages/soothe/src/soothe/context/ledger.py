"""Ledger manager for the Context Engine."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from langchain_core.messages import AIMessage, BaseMessage, SystemMessage

logger = logging.getLogger(__name__)


@dataclass
class _LedgerEntry:
    """Internal tagged ledger entry."""

    message: BaseMessage
    phase: str | None = None
    _dump_cache: dict | None = None
    """Cached ``message.model_dump()`` for persistence snapshots.

    Ledger messages are immutable once recorded (graph-state updates create
    new message instances, and compaction replaces entries wholesale), so the
    dump can be computed once per entry instead of per save.
    """


def _phase_histogram(entries: list[_LedgerEntry]) -> str:
    """Return a compact `phase=count` summary for log lines."""
    counts = Counter(e.phase or "untagged" for e in entries)
    return ",".join(f"{phase}={count}" for phase, count in counts.items())


@dataclass
class LedgerManager:
    """Manages the loop message ledger with phase tagging and compaction.

    Compaction is in-memory working-set trimming, not history destruction:
    evicted entries move to an append-only archive that persistence snapshots
    include ahead of the live entries. In-memory readers (`get_messages`,
    `entries`) see live entries only.

    Attributes:
        max_entries: Live-list cap. `0` (default) keeps the full history in
            the live list; a positive cap evicts oldest-first on overflow.
        max_archived_entries: Cap on archived (evicted) entries retained for
            persistence. `0` keeps the archive unbounded; a positive cap
            drops archive entries oldest-first (the only unrecoverable drop).
        compact_fn: Optional summarizer for evicted entries; its summary is
            prepended to the live list as a `compacted` SystemMessage.
    """

    max_entries: int = 0
    compact_fn: Callable[[list[_LedgerEntry]], str | None] | None = None
    max_archived_entries: int = 2000
    _entries: list[_LedgerEntry] = field(default_factory=list)
    _evicted: list[_LedgerEntry] = field(default_factory=list)
    _revision: int = field(default=0)

    def record_message(self, message: BaseMessage, phase: str) -> None:
        """Append a message to the live ledger with phase metadata."""
        self._entries.append(_LedgerEntry(message=message, phase=phase))
        self._revision += 1
        if self.max_entries > 0 and len(self._entries) > self.max_entries:
            self.compact()

    @property
    def revision(self) -> int:
        """Monotonic revision counter; changes on every live-list mutation.

        Archive appends never bump the revision: they are not live mutations,
        so readers keying memoization on `revision` stay correct.
        """
        return self._revision

    def get_messages(self, phases: list[str] | None = None) -> list[BaseMessage]:
        """Return live messages, optionally filtered by phase."""
        if phases is None:
            return [e.message for e in self._entries]
        phase_set = set(phases)
        return [e.message for e in self._entries if e.phase in phase_set]

    def compact(self) -> None:
        """Evict oldest live entries past `max_entries` into the archive."""
        if self.max_entries <= 0:
            return
        if len(self._entries) <= self.max_entries:
            return

        excess = len(self._entries) - self.max_entries
        old_entries = self._entries[:excess]
        self._archive(old_entries)

        if self.compact_fn is not None:
            try:
                summary = self.compact_fn(old_entries)
            except Exception:
                logger.warning(
                    "Compaction function failed; %d entries (%s) survive in the archive only",
                    len(old_entries),
                    _phase_histogram(old_entries),
                    exc_info=True,
                )
                self._entries = self._entries[excess:]
                self._revision += 1
                return
            self._entries = self._entries[excess:]
            if summary:
                self._entries = [
                    _LedgerEntry(message=SystemMessage(content=summary), phase="compacted"),
                    *self._entries,
                ]
            self._revision += 1
            return

        logger.info(
            "ledger compacted: archived=%d phases=%s",
            len(old_entries),
            _phase_histogram(old_entries),
        )
        self._entries = self._entries[excess:]
        self._revision += 1

    def restore(self, messages: list[tuple[BaseMessage, str | None]]) -> None:
        """Bulk-replace the live list with a persisted message sequence.

        Overflow past `max_entries` routes to the archive in a single
        compaction step, so restoring a capped ledger logs once instead of
        once per entry.

        Args:
            messages: `(message, phase)` pairs in original record order.
        """
        self.clear()
        self._entries = [_LedgerEntry(message=msg, phase=phase) for msg, phase in messages]
        self._revision += 1
        if self.max_entries > 0 and len(self._entries) > self.max_entries:
            self.compact()

    def _archive(self, entries: list[_LedgerEntry]) -> None:
        """Append evicted entries to the archive, honoring the archive cap."""
        self._evicted.extend(entries)
        if self.max_archived_entries > 0 and len(self._evicted) > self.max_archived_entries:
            dropped = len(self._evicted) - self.max_archived_entries
            logger.warning(
                "ledger archive over cap (%d): dropped %d entries oldest-first (phases=%s)",
                self.max_archived_entries,
                dropped,
                _phase_histogram(self._evicted[:dropped]),
            )
            self._evicted = self._evicted[dropped:]

    def entries(self, phases: list[str] | None = None) -> list[tuple[BaseMessage, str | None]]:
        """Return live (message, phase) tuples, optionally filtered by phase."""
        if phases is None:
            return [(e.message, e.phase) for e in self._entries]
        phase_set = set(phases)
        return [(e.message, e.phase) for e in self._entries if e.phase in phase_set]

    def dump_entries(self, include_archive: bool = True) -> list[tuple[dict, str | None, str]]:
        """Return ``(dump, phase, message_type)`` per entry for persistence.

        Archive entries come first (oldest history), then live entries. Each
        entry's ``model_dump`` is computed once and memoized on the entry, so
        repeated saves only serialize newly recorded messages.

        Args:
            include_archive: When False, dump live entries only.
        """
        out: list[tuple[dict, str | None, str]] = []
        source: list[_LedgerEntry] = (
            [*self._evicted, *self._entries] if include_archive else self._entries
        )
        for entry in source:
            dump = entry._dump_cache
            if dump is None:
                dump = entry.message.model_dump()
                entry._dump_cache = dump
            out.append((dump, entry.phase, type(entry.message).__name__))
        return out

    def set_step_report(self, step_id: str, step_report: str) -> bool:
        """Backfill the step report on a step's live execute AI row.

        The parallel wave records the ledger pair as soon as a step finishes
        — before its fast-model completion report resolves — so this method
        attaches the late report to the row. The dump cache is dropped and
        the revision bumped so persistence snapshots and revision-keyed
        readers observe the mutation.

        Args:
            step_id: Id of the execute step whose AI row gets the report.
            step_report: Detailed step completion report text.

        Returns:
            True when a live execute AI row without a report was found and
            updated; False otherwise.
        """
        for entry in reversed(self._entries):
            if entry.phase != "execute_step":
                continue
            msg = entry.message
            if not isinstance(msg, AIMessage):
                continue
            if getattr(msg, "step_id", None) != step_id:
                continue
            if getattr(msg, "step_report", None) is not None:
                continue
            try:
                msg.step_report = step_report
            except Exception:
                logger.warning(
                    "Ledger step_report backfill rejected on %s",
                    type(msg).__name__,
                    exc_info=True,
                )
                return False
            entry._dump_cache = None
            self._revision += 1
            return True
        return False

    def clear(self) -> None:
        """Remove all live and archived entries."""
        self._entries.clear()
        self._evicted.clear()
        self._revision += 1
