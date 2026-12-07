"""Stream event fan-out and heartbeat wire-path tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import MagicMock

import pytest

from soothe.config import SootheConfig
from soothe.sloop.engine.execute.executor import Executor, _dispatch_retry_stream_event
from soothe.sloop.engine.execute.graph_interrupt import (
    STEP_DISPATCH_RETRY_EVENT,
    STEP_HEARTBEAT_EVENT,
)
from soothe.sloop.engine.execute.step_wave_types import (
    StreamEvent,
    _append_parallel_stream_event,
)


def test_append_parallel_stream_event_skips_events_list_when_live_queue() -> None:
    """Live parallel execute must not duplicate wire events on the step result."""
    events: list[StreamEvent] = []
    queue: asyncio.Queue[StreamEvent] = asyncio.Queue()
    wire: StreamEvent = ((), "custom", {"type": "tool_call_update"})

    _append_parallel_stream_event(events, wire, queue)

    assert events == []
    assert queue.get_nowait() == wire


def test_append_parallel_stream_event_retains_events_without_live_queue() -> None:
    """Direct callers without a live queue still accumulate events on the result."""
    events: list[StreamEvent] = []
    wire: StreamEvent = ((), "custom", {"type": "tool_call_update"})

    _append_parallel_stream_event(events, wire, None)

    assert events == [wire]


@pytest.mark.asyncio
async def test_stream_and_collect_forwards_step_heartbeat_custom_event() -> None:
    """Custom heartbeat chunks from interrupt_resume reach wire consumers."""
    heartbeat: StreamEvent = ((), "custom", {"type": STEP_HEARTBEAT_EVENT, "step_id": "S1"})

    async def fake_stream() -> AsyncIterator[StreamEvent]:
        yield heartbeat

    executor = Executor(MagicMock())
    wire_rows = [
        row
        async for row in executor._stream_and_collect(fake_stream(), step_id="S1")
        if row.event is not None
    ]

    assert wire_rows[0].event == heartbeat


def test_dispatch_retry_stream_event_carries_attempt_context() -> None:
    """Dispatch retries reach clients as typed custom stream events."""
    event = _dispatch_retry_stream_event("GDK-01", 2, 6, 240.0)

    assert event == (
        (),
        "custom",
        {
            "type": STEP_DISPATCH_RETRY_EVENT,
            "step_id": "GDK-01",
            "attempt": 2,
            "max_attempts": 6,
            "idle_seconds": 240.0,
        },
    )


@pytest.mark.asyncio
async def test_stream_and_collect_stamps_step_id_into_message_metadata() -> None:
    """``messages`` wire events carry the owning step's id stamped on metadata.

    Parallel-wave steps are direct top-level CoreAgent streams whose LLM
    chunks all share the root namespace ``()`` — the stamped key is the step
    attribution reasoning routing consults downstream.
    """
    from langchain_core.messages import AIMessageChunk

    reasoning_chunk = AIMessageChunk(
        content="",
        additional_kwargs={"reasoning_content": "considering the router mesh"},
    )
    base_meta = {"langgraph_node": "agent"}

    async def fake_stream() -> AsyncIterator[StreamEvent]:
        yield ((), "messages", (reasoning_chunk, base_meta))

    executor = Executor(MagicMock())
    wire_rows = [
        row
        async for row in executor._stream_and_collect(fake_stream(), step_id="NMF-01")
        if row.event is not None
    ]

    assert wire_rows, "expected a messages wire event"
    _ns, mode, data = wire_rows[0].event
    assert mode == "messages"
    _msg, meta = data
    assert meta["step_id"] == "NMF-01"
    assert meta["langgraph_node"] == "agent"
    # The base metadata dict must not be mutated in place.
    assert base_meta == {"langgraph_node": "agent"}


@pytest.mark.asyncio
async def test_interrupt_resume_emits_raw_tuple_on_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """heartbeat must be a LangGraph tuple for ``_stream_and_collect`` to wrap it."""
    monkeypatch.setattr(
        "soothe.sloop.engine.execute.graph_interrupt._STREAM_HEARTBEAT_INTERVAL_S",
        0.15,
    )

    async def blocking_stream() -> AsyncIterator[str]:
        await asyncio.sleep(5.0)
        if False:  # pragma: no cover
            yield "never"

    mock_agent = MagicMock()
    mock_agent.execution_astream = MagicMock(return_value=blocking_stream())
    executor = Executor(mock_agent)

    stream = executor._core_agent_astream_with_interrupt_resume(
        {"messages": []},
        {},
        step_id="HB-01",
    )

    first = await asyncio.wait_for(anext(stream), timeout=1.0)
    assert isinstance(first, tuple)
    assert first[0] == ()
    assert first[1] == "custom"
    assert first[2]["type"] == STEP_HEARTBEAT_EVENT
    assert first[2]["step_id"] == "HB-01"

    await stream.aclose()


@pytest.mark.asyncio
async def test_interrupt_resume_dispatch_idle_disabled_without_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Graph stream reader gets idle_timeout=0 when config is absent."""

    class _FakeReader:
        def __init__(
            self,
            _chunk_iter: AsyncIterator[str],
            *,
            step_id: str | None = None,
            heartbeat_interval: float | None = None,
            idle_timeout: float | None = None,
        ) -> None:
            _ = step_id, heartbeat_interval
            self.idle_timeout = idle_timeout

        async def read_next(self) -> str:
            raise StopAsyncIteration

        async def cancel(self) -> None:
            return None

    captured: dict[str, float | None] = {}

    def _reader_factory(*args: object, **kwargs: object) -> _FakeReader:
        reader = _FakeReader(*args, **kwargs)
        captured["idle_timeout"] = reader.idle_timeout
        return reader

    monkeypatch.setattr(
        "soothe.sloop.engine.execute.executor.GraphStreamChunkReader",
        _reader_factory,
    )

    async def empty_stream() -> AsyncIterator[str]:
        if False:  # pragma: no cover
            yield "never"

    mock_agent = MagicMock()
    mock_agent.execution_astream = MagicMock(return_value=empty_stream())
    mock_agent.can_read_graph_state = False
    executor = Executor(mock_agent)

    stream = executor._core_agent_astream_with_interrupt_resume(
        {"messages": []},
        {},
        step_id="S-01",
    )
    with pytest.raises(StopAsyncIteration):
        await anext(stream)

    assert captured["idle_timeout"] == 0


@pytest.mark.asyncio
async def test_interrupt_resume_uses_config_dispatch_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Graph stream reader should honor agent.loop.dispatch_idle_seconds."""

    class _FakeReader:
        def __init__(
            self,
            _chunk_iter: AsyncIterator[str],
            *,
            step_id: str | None = None,
            heartbeat_interval: float | None = None,
            idle_timeout: float | None = None,
        ) -> None:
            _ = step_id, heartbeat_interval
            self.idle_timeout = idle_timeout

        async def read_next(self) -> str:
            raise StopAsyncIteration

        async def cancel(self) -> None:
            return None

    captured: dict[str, float | None] = {}

    def _reader_factory(*args: object, **kwargs: object) -> _FakeReader:
        reader = _FakeReader(*args, **kwargs)
        captured["idle_timeout"] = reader.idle_timeout
        return reader

    monkeypatch.setattr(
        "soothe.sloop.engine.execute.executor.GraphStreamChunkReader",
        _reader_factory,
    )

    async def empty_stream() -> AsyncIterator[str]:
        if False:  # pragma: no cover
            yield "never"

    mock_agent = MagicMock()
    mock_agent.execution_astream = MagicMock(return_value=empty_stream())
    mock_agent.can_read_graph_state = False
    config = SootheConfig()
    config.agent.loop.dispatch_idle_seconds = 120
    executor = Executor(mock_agent, config=config)

    stream = executor._core_agent_astream_with_interrupt_resume(
        {"messages": []},
        {},
        step_id="S-01",
    )
    with pytest.raises(StopAsyncIteration):
        await anext(stream)

    assert captured["idle_timeout"] == 120


@pytest.mark.asyncio
async def test_stream_and_collect_suppresses_wire_for_pre_streamed_ai_message() -> None:
    """On clarification resume the pre-interrupt AIMessage is re-streamed by
    the HITL middleware.  Its wire events must be suppressed so the tool call
    is not rendered twice in the TUI."""

    from langchain_core.messages import AIMessage

    ai_msg = AIMessage(
        content="",
        id="ai-pre-interrupt",
        tool_calls=[
            {
                "name": "run_command",
                "args": {"command": "rm -rf build/"},
                "id": "tc-1",
                "type": "tool_call",
            }
        ],
    )
    # ``messages`` stream-mode chunk: (namespace, mode, (message, metadata))
    msg_chunk: StreamEvent = ((), "messages", (ai_msg, {}))

    async def fake_stream() -> AsyncIterator[StreamEvent]:
        yield msg_chunk

    executor = Executor(MagicMock())
    wire_events = [
        row
        async for row in executor._stream_and_collect(
            fake_stream(),
            step_id="S1",
            pre_streamed_message_ids=frozenset({"ai-pre-interrupt"}),
        )
        if row.event is not None
    ]

    assert wire_events == []


@pytest.mark.asyncio
async def test_stream_and_collect_emits_wire_when_not_pre_streamed() -> None:
    """A fresh AIMessage (not in the checkpoint set) still emits wire events."""

    from langchain_core.messages import AIMessage

    ai_msg = AIMessage(
        content="",
        id="ai-fresh",
        tool_calls=[
            {"name": "run_command", "args": {"command": "ls"}, "id": "tc-2", "type": "tool_call"}
        ],
    )
    msg_chunk: StreamEvent = ((), "messages", (ai_msg, {}))

    async def fake_stream() -> AsyncIterator[StreamEvent]:
        yield msg_chunk

    executor = Executor(MagicMock())
    wire_events = [
        row
        async for row in executor._stream_and_collect(
            fake_stream(),
            step_id="S1",
            pre_streamed_message_ids=frozenset({"some-other-id"}),
        )
        if row.event is not None
    ]

    assert len(wire_events) > 0


@pytest.mark.asyncio
async def test_stream_and_collect_no_suppression_without_checkpoint_ids() -> None:
    """When pre_streamed_message_ids is None (fresh step), no suppression."""

    from langchain_core.messages import AIMessage

    ai_msg = AIMessage(
        content="",
        id="ai-fresh",
        tool_calls=[
            {"name": "run_command", "args": {"command": "ls"}, "id": "tc-3", "type": "tool_call"}
        ],
    )
    msg_chunk: StreamEvent = ((), "messages", (ai_msg, {}))

    async def fake_stream() -> AsyncIterator[StreamEvent]:
        yield msg_chunk

    executor = Executor(MagicMock())
    wire_events = [
        row
        async for row in executor._stream_and_collect(
            fake_stream(),
            step_id="S1",
        )
        if row.event is not None
    ]

    assert len(wire_events) > 0


# ── Streamed-token newline assembly (loop 080c) ───────────────


@pytest.mark.asyncio
async def test_stream_and_collect_concatenates_token_deltas_without_newlines() -> None:
    """AIMessageChunk token deltas join into one part — no per-delta newline.

    Loop 080c rendered "the L\\nLM" because token deltas were joined as
    content blocks with newline separators. Deltas of one streaming hop
    must concatenate directly.
    """
    from langchain_core.messages import AIMessageChunk

    async def fake_stream() -> AsyncIterator[StreamEvent]:
        for delta in ("I'll", " start by", " exploring the", " LLM summary"):
            yield ((), "messages", (AIMessageChunk(content=delta), {}))

    executor = Executor(MagicMock())
    final = [
        row async for row in executor._stream_and_collect(fake_stream()) if row.output is not None
    ]

    assert final
    assert final[-1].output == "I'll start by exploring the LLM summary"


@pytest.mark.asyncio
async def test_stream_and_collect_separates_ai_text_from_tool_output() -> None:
    """AI narration and tool payload stay newline-separated parts."""
    from langchain_core.messages import AIMessageChunk, ToolMessage

    async def fake_stream() -> AsyncIterator[StreamEvent]:
        yield ((), "messages", (AIMessageChunk(content="Reading the file now."), {}))
        yield (
            (),
            "messages",
            (ToolMessage(content="file body", tool_call_id="t1", name="read_file"), {}),
        )

    executor = Executor(MagicMock())
    final = [
        row async for row in executor._stream_and_collect(fake_stream()) if row.output is not None
    ]

    assert final
    assert final[-1].output == "Reading the file now.\nfile body"


@pytest.mark.asyncio
async def test_stream_and_collect_separates_ai_deltas_across_tool_boundary() -> None:
    """AI deltas after a tool result start a new part, not appended to the prior hop."""
    from langchain_core.messages import AIMessageChunk, ToolMessage

    async def fake_stream() -> AsyncIterator[StreamEvent]:
        yield ((), "messages", (AIMessageChunk(content="First hop narration."), {}))
        yield ((), "messages", (ToolMessage(content="result", tool_call_id="t1", name="grep"), {}))
        yield ((), "messages", (AIMessageChunk(content="Second hop"), {}))
        yield ((), "messages", (AIMessageChunk(content=" narration."), {}))

    executor = Executor(MagicMock())
    final = [
        row async for row in executor._stream_and_collect(fake_stream()) if row.output is not None
    ]

    assert final
    assert final[-1].output == "First hop narration.\nresult\nSecond hop narration."


def test_assemble_assistant_text_concatenates_chunks_within_hop() -> None:
    """Chunk deltas within one hop concatenate; hops separate with a paragraph."""
    from langchain_core.messages import AIMessageChunk, ToolMessage

    executor = Executor(MagicMock())
    messages = [
        AIMessageChunk(content="Processed "),
        AIMessageChunk(content="the input."),
        ToolMessage(content="ok", tool_call_id="t1", name="run_command"),
        AIMessageChunk(content="Now let me"),
        AIMessageChunk(content=" continue."),
    ]
    text = executor._assemble_assistant_text_from_stream_messages(messages)
    assert text == "Processed the input.\n\nNow let me continue."


def test_assemble_assistant_text_prefers_longer_final_ai_message() -> None:
    """A longer trailing non-chunk AIMessage still wins over accumulated chunks."""
    from langchain_core.messages import AIMessage, AIMessageChunk

    executor = Executor(MagicMock())
    messages = [
        AIMessageChunk(content="short"),
        AIMessage(content="The full final answer with complete detail."),
    ]
    text = executor._assemble_assistant_text_from_stream_messages(messages)
    assert text == "The full final answer with complete detail."
