"""Per-thread checkpoint message-id cache (IG-831 P12).

The pre-stream checkpoint read only happens on a thread's first dispatch;
later dispatches reuse the cache. A clarification resume drops the thread's
cached ids so the read reflects externally-mutated checkpoint state.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import HumanMessage

from soothe.context.engine import ContextEngine
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _make_executor() -> tuple[Executor, list[str]]:
    """Executor whose graph-state read records each read thread id."""
    agent = MagicMock()
    agent.can_read_graph_state = True
    ce = _make_ce()
    executor = Executor(agent, max_parallel_steps=1, context_engine=ce)
    reads: list[str] = []

    async def fake_read(*_args: Any, **kwargs: Any) -> Any:
        tid = (kwargs.get("graph_config") or {}).get("configurable", {}).get("thread_id")
        reads.append(tid)
        return MagicMock(values={"messages": [HumanMessage(id="m-1", content="x")]})

    executor._aget_graph_state = fake_read  # type: ignore[method-assign]
    return executor, reads


@pytest.mark.asyncio
async def test_second_dispatch_hits_cache_no_second_read() -> None:
    executor, reads = _make_executor()

    ids1 = await executor._checkpoint_message_ids_for_dispatch("t-1")
    ids2 = await executor._checkpoint_message_ids_for_dispatch("t-1")

    assert reads == ["t-1"]
    assert ids1 == frozenset({"m-1"})
    assert ids2 == ids1


@pytest.mark.asyncio
async def test_distinct_threads_each_read_once() -> None:
    executor, reads = _make_executor()

    await executor._checkpoint_message_ids_for_dispatch("t-a")
    await executor._checkpoint_message_ids_for_dispatch("t-b")
    await executor._checkpoint_message_ids_for_dispatch("t-a")

    assert reads == ["t-a", "t-b"]


@pytest.mark.asyncio
async def test_clarification_resume_invalidates_cached_ids() -> None:
    """A resume payload forces a fresh read even on a cached thread."""
    executor, reads = _make_executor()

    await executor._checkpoint_message_ids_for_dispatch("t-1")
    assert reads == ["t-1"]

    executor._clarification_resume_answer_payload = {"answer": "approved"}
    await executor._checkpoint_message_ids_for_dispatch("t-1")
    assert reads == ["t-1", "t-1"]

    # After the resumed turn ends (payload cleared), the read re-seeded the
    # cache and the next dispatch hits it again.
    executor._clarification_resume_answer_payload = None
    await executor._checkpoint_message_ids_for_dispatch("t-1")
    assert reads == ["t-1", "t-1"]


@pytest.mark.asyncio
async def test_no_graph_state_access_yields_empty_ids() -> None:
    """Without checkpointer-backed graph state the ids stay empty."""
    agent = MagicMock()
    agent.can_read_graph_state = False
    executor = Executor(agent, max_parallel_steps=1, context_engine=_make_ce())

    assert await executor._checkpoint_message_ids_for_dispatch("t-x") == frozenset()
    assert executor._thread_message_ids == {}
