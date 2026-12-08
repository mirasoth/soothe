"""Ledger AI-content resolution: one decision, no tool-payload leaks.

`_resolve_final_assistant_text` decides the canonical step text once —
last-hop text, budget-pre-hop text, or the payload-stripped buffer — using
the collector-recorded `tool_payload_lines` (post-truncation), so oversized
tool outputs cannot leak into ledger AI rows.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from soothe.sloop.engine.execute.executor import Executor


def _executor() -> Executor:
    return Executor(MagicMock(), max_parallel_steps=1, context_engine=MagicMock())


@pytest.mark.asyncio
async def test_oversized_tool_output_strips_from_fallback() -> None:
    """A truncated tool payload cannot leak into the resolved ledger text."""

    big = "LEAK-MARKER-" + "x" * 20_000
    chunks_yielded: list[Any] = []

    async def stream():
        yield (
            (),
            "messages",
            (ToolMessage(content=big, tool_call_id="c1", name="run_command"), {}),
        )

    ex = _executor()
    finalized = None
    async for chunk in ex._collect_stream(stream(), step_id="s1"):
        if chunk.output is not None:
            finalized = chunk
        else:
            chunks_yielded.append(chunk)

    assert finalized is not None
    # The buffer holds the truncated preview; the collector recorded exactly
    # the appended (truncated) line — shorter than the oversized payload.
    # run_command is a code_exec tool: its cap is the code-exec cap.
    from soothe.config.constants import DEFAULT_CODE_EXEC_MAX_OUTPUT_CHARS

    assert "LEAK-MARKER-" in finalized.output
    assert finalized.tool_payload_lines
    assert all(
        len(line) <= DEFAULT_CODE_EXEC_MAX_OUTPUT_CHARS + 64
        for line in finalized.tool_payload_lines
    )
    assert all(line in finalized.output for line in finalized.tool_payload_lines)

    resolved = ex._resolve_final_assistant_text(
        messages=list(finalized.messages),
        output=finalized.output,
        hit_tool_budget=False,
        tool_payload_lines=finalized.tool_payload_lines,
    )
    assert "LEAK-MARKER-" not in resolved
    assert "x" * 100 not in resolved
    assert resolved == ""


def test_normal_path_returns_last_hop_text() -> None:
    ex = _executor()
    resolved = ex._resolve_final_assistant_text(
        messages=[
            AIMessageChunk(content="first hop"),
            ToolMessage(content="results", tool_call_id="c1"),
            AIMessageChunk(content="Final answer: "),
            AIMessageChunk(content="42 files."),
        ],
        output="first hop\nresults\nFinal answer: 42 files.",
        hit_tool_budget=False,
        tool_payload_lines=frozenset({"results"}),
    )
    assert resolved == "Final answer: 42 files."


def test_budget_cut_returns_pre_budget_hop_text() -> None:
    ex = _executor()
    resolved = ex._resolve_final_assistant_text(
        messages=[
            AIMessage(content="Hop one: exploring."),
            ToolMessage(content="out-1", tool_call_id="c1"),
            AIMessage(content="Hop two: narrowing."),
            ToolMessage(content="out-2", tool_call_id="c2"),
        ],
        output="Hop one: exploring.\nout-1\nHop two: narrowing.\nout-2",
        hit_tool_budget=True,
        tool_payload_lines=frozenset({"out-1", "out-2"}),
    )
    assert resolved == "Hop two: narrowing."


def test_stripped_fallback_preserves_narration() -> None:
    ex = _executor()
    resolved = ex._resolve_final_assistant_text(
        messages=[ToolMessage(content="raw output", tool_call_id="c1")],
        output="Narration one.\n\nraw output\n\nNarration two.",
        hit_tool_budget=False,
        tool_payload_lines=frozenset({"raw output"}),
    )
    assert resolved == "Narration one.\n\nNarration two."
