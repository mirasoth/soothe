"""Same-thread todo continuation after a clarification answer."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


def unfinished_todos(todos: Any) -> list[dict[str, Any]]:
    """Return todo rows whose status is not `completed`."""
    if not isinstance(todos, list):
        return []
    return [
        item
        for item in todos
        if isinstance(item, dict) and str(item.get("status") or "").lower() != "completed"
    ]


def format_unfinished_todos(todos: list[dict[str, Any]]) -> str:
    """Render unfinished todo rows as status-tagged bullet lines."""
    lines: list[str] = []
    for item in todos:
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        lines.append(f"- [{item.get('status') or 'pending'}] {content}")
    return "\n".join(lines)


@dataclass
class TodoContinuation:
    """Re-enter one step thread until its todo list is finished after a resume.

    `todos_provider` reads the thread's checkpoint todo channel;
    `input_builder` composes one graph input for that thread.
    """

    todos_provider: Callable[[], Awaitable[Any]]
    input_builder: Callable[[list[dict[str, Any]]], dict[str, Any]]
    max_hops: int
    hops: int = 0

    async def next_input(self) -> dict[str, Any] | None:
        """Return one continuation input, or None when finished or capped."""
        if self.hops >= self.max_hops:
            return None
        pending = unfinished_todos(await self.todos_provider())
        if not pending:
            return None
        self.hops += 1
        return self.input_builder(pending)


__all__ = ["TodoContinuation", "format_unfinished_todos", "unfinished_todos"]
