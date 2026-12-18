"""Durable per-loop transcript ledger (SQLite or PostgreSQL via display store).

The persisted mutation log is the single source of truth: card mutations
plus ``goal_boundary`` markers that terminate completed goals. The in-memory
fold tracks only the live segment (cards after the last boundary); earlier
segments stay readable via ``history_segments`` for resume replay.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from soothe.display.card_ledger import (
    CardMutation,
    InMemoryCardLedger,
    build_header_mutation,
    card_to_wire_dict,
    rewrite_boundary_tail,
    utc_now_iso,
)

from soothe_daemon.display.display_store import get_display_card_store

if TYPE_CHECKING:
    from soothe.display.transcript_types import MessageData

logger = logging.getLogger(__name__)


class LoopCardLedger:
    """Durable transcript ledger for one loop (backend from `get_display_card_store`)."""

    def __init__(
        self,
        *,
        loop_id: str,
        created_by: str = "soothe-daemon",
    ) -> None:
        self._loop_id = loop_id
        self._created_by = created_by
        self._store = get_display_card_store()
        self._inner = InMemoryCardLedger(loop_id=loop_id)
        self._lock = asyncio.Lock()
        self._loaded = False
        self._mutations: list[CardMutation] = []
        # Incremental segment fold: boundaries and their (immutable) card
        # lists are maintained as mutations arrive instead of re-folding the
        # whole persisted log on every history fetch.
        self._boundaries: list[CardMutation] = []
        self._segment_cards: list[list[MessageData]] = []

    @property
    def loop_id(self) -> str:
        return self._loop_id

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    def card_count(self) -> int:
        return self._inner.card_count()

    def snapshot(self) -> list[MessageData]:
        return self._inner.snapshot()

    def next_seq(self) -> int:
        return self._inner.next_seq

    def lock(self) -> asyncio.Lock:
        return self._lock

    @property
    def boundaries(self) -> list[CardMutation]:
        """Goal boundary markers committed so far, in order."""
        return self._inner.boundaries

    async def ensure_loaded(self) -> None:
        """Load mutations from the display card store or initialize a header row."""
        async with self._lock:
            if self._loaded:
                return
            await asyncio.to_thread(self._load_or_initialize_sync)
            self._loaded = True

    def _load_or_initialize_sync(self) -> None:
        mutations = self._store.list_mutations(self._loop_id)
        if not mutations:
            header = build_header_mutation(
                loop_id=self._loop_id,
                created_by=self._created_by,
            )
            self._store.append_mutations(self._loop_id, [header])
            mutations = [header]

        self._recompute_segments(mutations, drop_inconsistent=True)

    def _recompute_segments(
        self,
        mutations: list[CardMutation],
        *,
        drop_inconsistent: bool,
    ) -> None:
        """Fold ``mutations`` into live state plus archived segments.

        Args:
            mutations: Full mutation log, in sequence order.
            drop_inconsistent: When True, log-and-skip mutations that fail to
                fold (cold loads tolerate legacy inconsistencies); when False,
                inconsistencies raise (internal writes must be consistent).
        """
        ledger = InMemoryCardLedger(loop_id=self._loop_id)
        boundaries: list[CardMutation] = []
        segment_cards: list[list[MessageData]] = []
        for mutation in mutations:
            if mutation.op == "goal_boundary":
                boundaries.append(mutation)
                segment_cards.append(ledger.snapshot())
                ledger.apply(mutation)
                continue
            try:
                ledger.apply(mutation)
            except ValueError as exc:
                if not drop_inconsistent:
                    raise
                logger.warning(
                    "Dropping inconsistent card mutation seq=%d for loop %s: %s",
                    mutation.seq,
                    self._loop_id,
                    exc,
                )
        self._inner = ledger
        self._mutations = mutations
        self._boundaries = boundaries
        self._segment_cards = segment_cards

    def _apply_mutation_incremental(self, mutation: CardMutation) -> None:
        """Apply one freshly persisted mutation to the incremental fold."""
        if mutation.op == "goal_boundary":
            self._boundaries.append(mutation)
            self._segment_cards.append(self._inner.snapshot())
        self._inner.apply(mutation)
        self._mutations.append(mutation)

    async def append(self, mutation: CardMutation) -> None:
        if not self._loaded:
            await self.ensure_loaded()
        async with self._lock:
            # Persist before applying so a store failure can never leave the
            # in-memory ledger ahead of disk (memory would otherwise never
            # reload, diverging until restart).
            await asyncio.to_thread(self._store.append_mutations, self._loop_id, [mutation])
            self._apply_mutation_incremental(mutation)

    async def append_many(self, mutations: Iterable[CardMutation]) -> None:
        items = list(mutations)
        if not items:
            return
        if not self._loaded:
            await self.ensure_loaded()
        async with self._lock:
            # Persist before applying: memory must never run ahead of disk.
            await asyncio.to_thread(self._store.append_mutations, self._loop_id, items)
            for mutation in items:
                self._apply_mutation_incremental(mutation)

    async def replace_with(self, mutations: Iterable[CardMutation]) -> None:
        """Rewrite the live segment's card mutations in the persisted log.

        Archived mutations (header, boundaries, and the cards folded before
        each boundary) are preserved verbatim; only the live segment's
        mutations are replaced by ``mutations`` with fresh sequence numbers.
        """
        items = list(mutations)
        if not self._loaded:
            await self.ensure_loaded()
        async with self._lock:
            prefix = self._mutations[: self._live_segment_start()]
            resequenced = self._resequenced(prefix, items)
            all_mutations = [*prefix, *resequenced]
            await asyncio.to_thread(self._store.replace_mutations, self._loop_id, all_mutations)
            self._recompute_segments(all_mutations, drop_inconsistent=False)
            self._loaded = True

    @staticmethod
    def _resequenced(
        prefix: list[CardMutation],
        items: list[CardMutation],
        *,
        marker: CardMutation | None = None,
    ) -> list[CardMutation]:
        """Resequence `items` (plus an optional trailing marker) after `prefix`.

        Shared by `replace_with` and `rewrite_last_boundary` so both rewrite
        paths assign sequence numbers the same way.
        """
        seq = max((mutation.seq for mutation in prefix), default=0)
        resequenced: list[CardMutation] = []
        for mutation in items:
            seq += 1
            resequenced.append(dataclasses.replace(mutation, seq=seq))
        if marker is not None:
            seq += 1
            resequenced.append(dataclasses.replace(marker, seq=seq))
        return resequenced

    async def rewrite_last_boundary(self, mutation: CardMutation) -> None:
        """Replace the trailing `goal_boundary`, merging its two segments.

        A clarification-resume turn closes the parked boundary instead of
        appending a new one, so one real goal keeps exactly one boundary.
        The parked boundary divided the pre-park cards from the resumed
        turn's cards; removing it merges them into one segment, terminated
        by ``mutation`` — `rewrite_boundary_tail` does the card merging
        (duplicate step-card creates become updates of the pre-park card;
        see that function for the full contract).
        """
        if not self._loaded:
            await self.ensure_loaded()
        async with self._lock:
            idx: int | None = None
            for i in range(len(self._mutations) - 1, -1, -1):
                if self._mutations[i].op == "goal_boundary":
                    idx = i
                    break
            if idx is None:
                msg = "rewrite_last_boundary: no trailing goal_boundary to replace"
                raise ValueError(msg)
            prefix = self._mutations[:idx]
            tail = self._mutations[idx + 1 :]

            pre_ledger = InMemoryCardLedger.from_mutations(prefix, loop_id=self._loop_id)
            rewritten = rewrite_boundary_tail(pre_ledger.snapshot(), tail)

            all_mutations = [*prefix, *self._resequenced(prefix, rewritten, marker=mutation)]
            await asyncio.to_thread(self._store.replace_mutations, self._loop_id, all_mutations)
            self._recompute_segments(all_mutations, drop_inconsistent=False)

    def _live_segment_start(self) -> int:
        """Index where the live segment begins in the persisted mutation log."""
        for idx in range(len(self._mutations) - 1, -1, -1):
            if self._mutations[idx].op == "goal_boundary":
                return idx + 1
        # No boundaries: the header is the immutable prefix.
        return min(1, len(self._mutations))

    def history_segments(
        self,
    ) -> tuple[list[tuple[CardMutation, list[MessageData]]], list[MessageData]]:
        """Fold the persisted log into ``(boundary marker, cards)`` segments.

        Returns the archived segments plus the live tail cards (the fold
        after the last boundary). Archived segments are maintained
        incrementally as mutations arrive, so repeated history fetches are
        O(live segment) instead of O(full mutation log). Mutation-level
        splitting keeps segment folds independent, so card ids that repeat
        across goals never collapse into one another.
        """
        return (
            list(zip(self._boundaries, self._segment_cards, strict=True)),
            self._inner.snapshot(),
        )

    def to_mutations_snapshot(
        self,
        cards: Iterable[MessageData] | None = None,
    ) -> list[CardMutation]:
        """Produce `create` mutations for the current or supplied card state.

        Args:
            cards: Cards to serialize; defaults to the live ledger snapshot.

        Returns:
            One `create` mutation per card in input order.
        """
        snapshot = list(cards) if cards is not None else self._inner.snapshot()
        return [
            CardMutation(
                seq=offset + 1,
                ts=utc_now_iso(),
                op="create",
                card_id=card.id,
                kind=str(card.type),
                data=card_to_wire_dict(card),
            )
            for offset, card in enumerate(snapshot)
        ]


__all__ = ["LoopCardLedger"]
