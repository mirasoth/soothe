"""Tests for StrangeLoop runner forwarding of tool message stream chunks."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from soothe_nano.wire.stream_tool_wire import STREAM_TOOL_CALL_UPDATE

from soothe.runner._runner_strange_loop import (
    _MSG_PAIR_LEN,
    _STREAM_CHUNK_LEN,
    _forward_messages_chunk,
    _is_ai_messages_stream_chunk,
    _is_tool_call_update_chunk,
    _is_tool_stream_chunk,
    _message_has_tool_invocation_metadata,
)
from soothe.sloop.engine.execute.graph_interrupt import (
    STEP_DISPATCH_RETRY_EVENT,
    STEP_HEARTBEAT_EVENT,
)
from soothe.sloop.utils.messages import (
    LoopAIMessageChunk,
    loop_message_assistant_output_phase,
)

# ---------------------------------------------------------------------------
# Test-only helpers (moved here from ``_runner_strange_loop.py``).
# These were never called by production code — only by this test module.
# They are kept verbatim so existing assertions remain meaningful.
# ---------------------------------------------------------------------------


def _is_ai_tool_invocation_messages_chunk(chunk: object) -> bool:
    """Return True for ``messages`` chunks that carry AI tool-call metadata.

    Forwards ``ToolMessage`` chunks but previously dropped all ``AIMessage`` chunks
    to avoid duplicating assistant prose. The TUI still needs AI chunks that contain
    ``tool_calls`` / ``tool_call_chunks`` so it can mount ``ToolCallMessage`` with args
    before tool results arrive (otherwise only orphan result rows with ``{}`` appear).
    """
    if not isinstance(chunk, tuple) or len(chunk) != _STREAM_CHUNK_LEN:
        return False
    _namespace, mode, data = chunk
    if mode != "messages":
        return False
    if not isinstance(data, (list, tuple)) or len(data) < _MSG_PAIR_LEN:
        return False
    return _message_has_tool_invocation_metadata(data[0])


def _is_subgraph_tool_call_update_chunk(chunk: object) -> bool:
    """Return True for namespaced ``tool_call.update`` custom events (compat)."""
    if not isinstance(chunk, tuple) or len(chunk) != _STREAM_CHUNK_LEN:
        return False
    namespace, _, _ = chunk
    return bool(namespace) and _is_tool_call_update_chunk(chunk)


def test_tool_stream_chunk_detects_tool_message() -> None:
    msg = ToolMessage(content="ok", tool_call_id="call-1", name="ls")
    chunk: tuple[tuple[str, ...], str, tuple[object, dict]] = (
        (),
        "messages",
        (msg, {}),
    )
    assert _is_tool_stream_chunk(chunk) is True


def test_tool_stream_chunk_detects_serialized_dict() -> None:
    chunk = (
        (),
        "messages",
        ({"type": "tool", "content": "x", "tool_call_id": "c1", "name": "glob"}, {}),
    )
    assert _is_tool_stream_chunk(chunk) is True


def test_tool_stream_chunk_rejects_ai_message() -> None:
    chunk = (
        (),
        "messages",
        (AIMessage(content="hello"), {}),
    )
    assert _is_tool_stream_chunk(chunk) is False


def test_tool_stream_chunk_rejects_custom_mode() -> None:
    msg = ToolMessage(content="ok", tool_call_id="call-1", name="ls")
    chunk = ((), "custom", (msg, {}))
    assert _is_tool_stream_chunk(chunk) is False


def test_ai_tool_invocation_chunk_with_tool_calls() -> None:
    msg = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "read_file",
                "args": {"file_path": "README.md"},
                "id": "call-1",
                "type": "tool_call",
            }
        ],
    )
    chunk = ((), "messages", (msg, {}))
    assert _is_ai_tool_invocation_messages_chunk(chunk) is True
    assert _forward_messages_chunk(chunk) is True


def test_plain_text_ai_forwarded_but_not_tool_invocation_chunk() -> None:
    chunk = ((), "messages", (AIMessage(content="hello"), {}))
    assert _is_ai_tool_invocation_messages_chunk(chunk) is False
    assert _is_ai_messages_stream_chunk(chunk) is True
    assert _forward_messages_chunk(chunk) is True


def test_forward_combines_tool_message_and_plain_ai() -> None:
    tool_chunk = ((), "messages", (ToolMessage(content="ok", tool_call_id="c1", name="ls"), {}))
    ai_plain = ((), "messages", (AIMessage(content="hi"), {}))
    assert _forward_messages_chunk(tool_chunk) is True
    assert _forward_messages_chunk(ai_plain) is True


def test_loop_assistant_chunk_is_forwarded() -> None:
    msg = LoopAIMessageChunk(
        content="syn",
        phase="goal_completion",
        thread_id="t-1",
        iteration=1,
    )
    chunk: tuple[tuple[str, ...], str, tuple[object, dict]] = ((), "messages", (msg, {}))
    assert loop_message_assistant_output_phase(msg) == "goal_completion"
    assert _forward_messages_chunk(chunk) is True


def test_plan_direct_chunk_is_forwarded() -> None:
    msg = LoopAIMessageChunk(
        content="I will complete this goal directly: count readmes",
        phase="plan_direct",
        thread_id="t-1",
        iteration=0,
    )
    chunk: tuple[tuple[str, ...], str, tuple[object, dict]] = ((), "messages", (msg, {}))
    assert loop_message_assistant_output_phase(msg) == "plan_direct"
    assert _forward_messages_chunk(chunk) is True


def test_human_message_not_forwarded() -> None:
    chunk = ((), "messages", (HumanMessage(content="hi"), {}))
    assert _forward_messages_chunk(chunk) is False


def test_wire_dict_human_not_forwarded() -> None:
    chunk = ((), "messages", ({"type": "human", "content": "x"}, {}))
    assert _forward_messages_chunk(chunk) is False


def test_subgraph_tool_call_update_forwarded() -> None:
    """Namespaced custom tool_call_update events should be forwarded."""
    chunk = (
        ("tools:abc123",),
        "custom",
        {
            "type": STREAM_TOOL_CALL_UPDATE,
            "tool_call_id": "DKG_01:t0:glob:0",
            "name": "glob",
            "args": {"pattern": "*.py"},
        },
    )
    assert _is_subgraph_tool_call_update_chunk(chunk) is True
    assert _forward_messages_chunk(chunk) is True


def test_main_graph_tool_call_update_forwarded() -> None:
    """Main-graph tool_call_update custom events are forwarded to clients."""
    chunk = (
        (),
        "custom",
        {
            "type": STREAM_TOOL_CALL_UPDATE,
            "tool_call_id": "DKG_01:s:edit_file:0",
            "name": "edit_file",
            "args": {
                "file_path": "/tmp/a.py",
                "old_string": "foo",
                "new_string": "bar",
            },
        },
    )
    assert _is_subgraph_tool_call_update_chunk(chunk) is False
    assert _is_tool_call_update_chunk(chunk) is True
    assert _forward_messages_chunk(chunk) is True


def test_empty_ai_chunk_not_forwarded() -> None:
    chunk = ((), "messages", (AIMessage(content=""), {}))
    assert _is_ai_messages_stream_chunk(chunk) is False
    assert _forward_messages_chunk(chunk) is False


def test_reasoning_only_ai_chunk_forwarded() -> None:
    """Reasoning-only chunks (empty content, captured thinking tokens) must reach the TUI.

    The provider emits ``AIMessageChunk(content="", additional_kwargs={"reasoning_content": ...})``
    at end-of-stream after stripping thinking tokens. Without forwarding, the TUI
    step card Reasoning branch never receives content.
    """
    from langchain_core.messages import AIMessageChunk

    from soothe.runner._runner_strange_loop import _ai_chunk_has_actionable_payload

    msg = AIMessageChunk(
        content="", additional_kwargs={"reasoning_content": "I should search first."}
    )
    chunk = ((), "messages", (msg, {}))
    assert _ai_chunk_has_actionable_payload(msg) is True
    assert _is_ai_messages_stream_chunk(chunk) is True
    assert _forward_messages_chunk(chunk) is True


def test_reasoning_only_dict_forwarded() -> None:
    """Wire-dict form of a reasoning-only chunk must also be forwarded."""
    from soothe.runner._runner_strange_loop import _ai_chunk_has_actionable_payload

    flat = {
        "type": "AIMessageChunk",
        "content": "",
        "additional_kwargs": {"reasoning_content": "thinking about the approach"},
    }
    assert _ai_chunk_has_actionable_payload(flat) is True
    assert _forward_messages_chunk(((), "messages", (flat, {}))) is True


def test_usage_only_ai_chunk_forwarded() -> None:
    """Providers emit a final chunk carrying only usage_metadata (no text/tools).

    Dropping it at the runner starves the TUI's per-step token accumulators so
    step cards and plan-panel rows show ``↑0 ↓0``.
    """
    from soothe.runner._runner_strange_loop import (
        _ai_chunk_has_actionable_payload,
        _message_has_usage_metadata,
    )

    msg = AIMessage(
        content="",
        usage_metadata={"input_tokens": 1500, "output_tokens": 300, "total_tokens": 1800},
    )
    chunk = ((), "messages", (msg, {}))
    assert _message_has_usage_metadata(msg) is True
    assert _ai_chunk_has_actionable_payload(msg) is True
    assert _is_ai_messages_stream_chunk(chunk) is True
    assert _forward_messages_chunk(chunk) is True


def test_usage_only_chunk_dict_forwarded() -> None:
    """Wire-dict form of a usage-only chunk (flat and OpenAI-style)."""
    from soothe.runner._runner_strange_loop import (
        _ai_chunk_has_actionable_payload,
        _message_has_usage_metadata,
    )

    # Flat LangChain-style usage_metadata
    flat = {
        "type": "AIMessageChunk",
        "content": "",
        "usage_metadata": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    }
    assert _message_has_usage_metadata(flat) is True
    assert _ai_chunk_has_actionable_payload(flat) is True
    assert _forward_messages_chunk(((), "messages", (flat, {}))) is True

    # OpenAI-style response_metadata.token_usage
    openai_style = {
        "type": "AIMessageChunk",
        "content": "",
        "response_metadata": {
            "token_usage": {"prompt_tokens": 200, "completion_tokens": 80, "total_tokens": 280}
        },
    }
    assert _message_has_usage_metadata(openai_style) is True
    assert _ai_chunk_has_actionable_payload(openai_style) is True
    assert _forward_messages_chunk(((), "messages", (openai_style, {}))) is True

    # Enveloped form {type, data: body}
    enveloped = {
        "type": "AIMessageChunk",
        "data": {
            "content": "",
            "usage_metadata": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
        },
    }
    assert _message_has_usage_metadata(enveloped) is True
    assert _ai_chunk_has_actionable_payload(enveloped) is True
    assert _forward_messages_chunk(((), "messages", (enveloped, {}))) is True


def test_empty_ai_chunk_with_tool_calls_still_forwarded() -> None:
    msg = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "edit_file",
                "args": {"file_path": "a.py"},
                "id": "call-1",
                "type": "tool_call",
            }
        ],
    )
    chunk = ((), "messages", (msg, {}))
    assert _is_ai_messages_stream_chunk(chunk) is True
    assert _forward_messages_chunk(chunk) is True


def test_curated_subagent_wire_custom_forwarded() -> None:
    """Curated soothe.subagent.* custom events reach WebSocket clients."""
    chunk = (
        ("tools:abc123",),
        "custom",
        {
            "type": "soothe.subagent.deep_research.started",
            "topic_preview": "OpenVela architecture",
        },
    )
    assert _forward_messages_chunk(chunk) is True


def test_browser_use_step_wire_custom_forwarded() -> None:
    """browser_use events must be foundation-registered or orphan cards stay empty."""
    import soothe_nano.subagents.browser_use.events  # noqa: F401

    chunk = (
        (),
        "custom",
        {
            "type": "soothe.subagent.browser_use.completed",
            "duration_ms": 12,
            "success": True,
            "summary": "navigated to example.com",
            "invocation_id": "abc",
        },
    )
    assert _forward_messages_chunk(chunk) is True


def test_subagent_progress_wire_custom_forwarded() -> None:
    chunk = (
        ("tools:abc123",),
        "custom",
        {
            "type": "soothe.subagent.deep_research.progress",
            "phase": "gather",
            "message": "Searching web",
        },
    )
    assert _forward_messages_chunk(chunk) is True


def test_custom_event_non_tool_update_not_forwarded() -> None:
    """Non-curated custom events should not be forwarded."""
    internal = (
        (),
        "custom",
        {"type": "soothe.internal.policy.checked", "verdict": "allow"},
    )
    assert _forward_messages_chunk(internal) is False


def test_internal_custom_event_not_forwarded() -> None:
    chunk = (
        (),
        "custom",
        {"type": "soothe.internal.policy.checked", "verdict": "allow"},
    )
    assert _forward_messages_chunk(chunk) is False


def test_llm_call_boundary_forwarded() -> None:
    """The LLM call boundary event must be forwarded to the TUI."""
    chunk = (
        (),
        "custom",
        {"type": "soothe.cognition.llm.call.boundary", "thread_id": "t-1"},
    )
    assert _forward_messages_chunk(chunk) is True


def test_llm_call_boundary_namespaced_forwarded() -> None:
    """Namespaced boundary events (from execute subgraphs) are forwarded."""
    chunk = (
        ("execute:thread-abc",),
        "custom",
        {"type": "soothe.cognition.llm.call.boundary", "thread_id": "t-1"},
    )
    assert _forward_messages_chunk(chunk) is True


def test_stream_heartbeat_and_dispatch_retry_forwarded() -> None:
    """Spinner-relevant stream notices must reach the TUI."""
    for event_type in (STEP_HEARTBEAT_EVENT, STEP_DISPATCH_RETRY_EVENT):
        chunk = (
            (),
            "custom",
            {"type": event_type, "step_id": "GDK-01"},
        )
        assert _forward_messages_chunk(chunk) is True
