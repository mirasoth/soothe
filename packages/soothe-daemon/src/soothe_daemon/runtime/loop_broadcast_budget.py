"""Per-loop in-flight broadcast budget (Phase 2.2)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class _LoopSlot:
    """One loop's semaphore plus the reservations that keep it alive."""

    __slots__ = ("reservations", "retired", "semaphore")

    def __init__(self, limit: int) -> None:
        self.semaphore = asyncio.Semaphore(limit)
        self.reservations = 0
        self.retired = False


class LoopBroadcastBudget:
    """Semaphore-backed budget keyed by `loop_id`.

    Args:
        max_in_flight_per_loop: Max concurrent in-flight broadcasts per loop.
        `0` disables limiting.
    """

    def __init__(self, max_in_flight_per_loop: int) -> None:
        self._limit = max(0, int(max_in_flight_per_loop))
        self._slots: dict[str, _LoopSlot] = {}
        self._guard = asyncio.Lock()

    @property
    def limit(self) -> int:
        """Configured per-loop in-flight cap (`0` = unlimited)."""
        return self._limit

    async def _reserve(self, loop_id: str) -> tuple[str, _LoopSlot] | None:
        """Return the loop's slot with one reservation taken under the guard."""
        if self._limit <= 0:
            return None
        key = str(loop_id or "").strip()
        if not key:
            return None
        async with self._guard:
            slot = self._slots.get(key)
            if slot is None:
                slot = _LoopSlot(self._limit)
                self._slots[key] = slot
            slot.reservations += 1
            return key, slot

    async def _release(self, key: str, slot: _LoopSlot) -> None:
        """Drop one reservation and evict a retired slot nobody holds."""
        async with self._guard:
            slot.reservations -= 1
            if slot.retired and slot.reservations <= 0 and self._slots.get(key) is slot:
                del self._slots[key]

    @asynccontextmanager
    async def slot(self, loop_id: str) -> AsyncIterator[None]:
        """Acquire one in-flight slot for `loop_id` until the broadcast completes."""
        reserved = await self._reserve(loop_id)
        if reserved is None:
            yield
            return
        key, slot = reserved
        try:
            await slot.semaphore.acquire()
            try:
                yield
            finally:
                slot.semaphore.release()
        finally:
            await self._release(key, slot)

    async def drop_loop(self, loop_id: str) -> None:
        """Retire cached semaphore state when a loop is garbage-collected.

        A slot with live reservations stays in place so a broadcast already
        holding it cannot be joined by a second one through a fresh semaphore;
        the last releaser evicts it.
        """
        key = str(loop_id or "").strip()
        if not key:
            return
        async with self._guard:
            slot = self._slots.get(key)
            if slot is None:
                return
            if slot.reservations <= 0:
                del self._slots[key]
            else:
                slot.retired = True


__all__ = ["LoopBroadcastBudget"]
