"""Tracked background-task registry so daemon shutdown drains every task.

Fire-and-forget `asyncio.create_task` calls are easy to leak: a task created
outside any registry keeps running after shutdown starts, and an unretrieved
task exception surfaces only as a GC-time warning. `TrackedTaskRegistry` keeps
a per-group set, consumes exceptions in the done callback, and lets
`SootheDaemon._stop_internal` cancel-and-await everything in one call.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_GROUP = "default"
"""Group used when a caller does not name one."""


class TrackedTaskRegistry:
    """Own fire-and-forget tasks and drain them on shutdown."""

    def __init__(self) -> None:
        """Initialize an empty registry."""
        self._tasks: dict[str, set[asyncio.Task[Any]]] = {}

    def spawn(
        self,
        name: str,
        coro: Coroutine[Any, Any, Any],
        *,
        group: str = DEFAULT_GROUP,
    ) -> asyncio.Task[Any]:
        """Create a tracked task.

        Args:
            name: Task name (surfaced in logs and `asyncio` debug output).
            coro: Coroutine to schedule. It is cancelled if the task is never
                scheduled (registry closed) — callers must pass a fresh
                coroutine, exactly as with `asyncio.create_task`.
            group: Drain group; tasks are drained together.

        Returns:
            The created task.
        """
        task = asyncio.create_task(coro, name=name)
        self._tasks.setdefault(group, set()).add(task)
        task.add_done_callback(lambda t, g=group: self._on_done(g, t))
        return task

    def track(self, task: asyncio.Task[Any], *, group: str = DEFAULT_GROUP) -> asyncio.Task[Any]:
        """Adopt an already-created task.

        Args:
            task: Task created elsewhere (e.g. by a third-party component).
            group: Drain group.

        Returns:
            The same task, for call-site chaining.
        """
        self._tasks.setdefault(group, set()).add(task)
        task.add_done_callback(lambda t, g=group: self._on_done(g, t))
        return task

    def active_count(self, *, group: str | None = None) -> int:
        """Return the number of unfinished tracked tasks.

        Args:
            group: Restrict the count to one group; `None` counts all.

        Returns:
            Count of tasks that have not completed yet.
        """
        buckets = (
            [self._tasks.get(group, set())] if group is not None else list(self._tasks.values())
        )
        return sum(1 for bucket in buckets for task in bucket if not task.done())

    def _on_done(self, group: str, task: asyncio.Task[Any]) -> None:
        """Drop the finished task and consume its exception."""
        bucket = self._tasks.get(group)
        if bucket is not None:
            bucket.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "Background task %s failed: %s",
                task.get_name(),
                exc,
                exc_info=exc,
            )

    async def drain(self, *, timeout: float | None = None) -> None:
        """Cancel every tracked task and await completion.

        Args:
            timeout: Optional bound on how long to wait after cancelling.
                Stragglers are logged, never raised.
        """
        pending = [
            task for bucket in self._tasks.values() for task in list(bucket) if not task.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            _, still_running = await asyncio.wait(pending, timeout=timeout)
            if still_running:
                logger.warning(
                    "%d background task(s) did not finish within %s during shutdown",
                    len(still_running),
                    f"{timeout:.1f}s" if timeout is not None else "the drain window",
                )
        self._tasks.clear()


__all__ = ["DEFAULT_GROUP", "TrackedTaskRegistry"]
