"""Unit tests for the single structured step-completion call."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage

from soothe.sloop.engine.execute.executor import Executor
from soothe.sloop.engine.execute.step_completion_report import (
    summarize_step_completion_report,
)
from soothe.sloop.engine.execute.step_wave_types import _ExecuteStepResult
from soothe.sloop.state.schemas import StepAction, StepExecutionRecord

_BOUNDARY = "soothe.sloop.engine.execute.step_completion_report.ainvoke_structured_traced"


def _output(
    summary: str = "I finished reviewing the API docs.", report: str = "Wrote docs."
) -> dict:
    """Return a structured-output payload."""
    return {"summary": summary, "report": report}


@pytest.mark.asyncio
async def test_summarize_step_completion_report_returns_structured_output() -> None:
    invoke = AsyncMock(return_value=_output(report="Edited api.py; ran 3 tests, all passed."))
    with patch(_BOUNDARY, new=invoke):
        result = await summarize_step_completion_report(
            human_content="EXECUTION TASK:\nReview API docs",
            ai_content="Here is the API summary.",
            outcome_content="tool calls: read_file(api.py)",
            fast_model=MagicMock(),
            max_words=50,
            max_chars=2000,
        )

    assert result is not None
    assert result.summary == "I finished reviewing the API docs."
    assert result.report == "Edited api.py; ran 3 tests, all passed."
    messages = invoke.await_args.args[1]
    assert len(messages) == 2
    assert "at most 50 words" in messages[0].content
    assert "at most 2000 characters" in messages[0].content
    assert "never restate completion status" in messages[0].content
    assert "EXECUTION TASK:\nReview API docs" in messages[1].content
    assert "Here is the API summary." in messages[1].content
    assert "tool calls: read_file(api.py)" in messages[1].content
    assert invoke.await_args.kwargs["schema_name"] == "StepCompletionOutput"
    assert invoke.await_args.kwargs["strict"] is True


@pytest.mark.asyncio
async def test_summarize_step_completion_report_does_not_truncate_summary() -> None:
    long_text = " ".join(f"word{i}" for i in range(60))
    with patch(_BOUNDARY, new=AsyncMock(return_value=_output(summary=long_text))):
        result = await summarize_step_completion_report(
            human_content="EXECUTION TASK:\ndo work",
            ai_content="done",
            fast_model=MagicMock(),
            max_words=50,
        )

    assert result is not None
    assert result.summary == long_text


@pytest.mark.asyncio
async def test_summarize_step_completion_report_discards_runaway_reply() -> None:
    """A reply far past the budget (model continued the step output) is dropped."""
    runaway = " ".join(f"word{i}" for i in range(400))
    with patch(_BOUNDARY, new=AsyncMock(return_value=_output(summary=runaway))):
        result = await summarize_step_completion_report(
            human_content="EXECUTION TASK:\ndo work",
            ai_content="done",
            fast_model=MagicMock(),
            max_words=50,
        )

    assert result is None


@pytest.mark.asyncio
async def test_summarize_step_completion_report_clips_report_at_char_limit() -> None:
    long_report = " ".join(f"word{i}" for i in range(600))
    with patch(_BOUNDARY, new=AsyncMock(return_value=_output(report=long_report))):
        result = await summarize_step_completion_report(
            human_content="EXECUTION TASK:\ndo work",
            ai_content="done",
            fast_model=MagicMock(),
            max_words=50,
            max_chars=200,
        )

    assert result is not None
    assert result.report.endswith("…")
    assert len(result.report) <= 201
    assert long_report.startswith(result.report[:-1])


@pytest.mark.asyncio
async def test_summarize_step_completion_report_uses_config_limits() -> None:
    invoke = AsyncMock(return_value=_output())
    config = MagicMock()
    config.agent.loop.step_completion_report_max_words = 50
    config.agent.loop.step_completion_report_max_chars = 500

    with patch(_BOUNDARY, new=invoke):
        await summarize_step_completion_report(
            human_content="EXECUTION TASK:\ndo work",
            ai_content="done",
            fast_model=MagicMock(),
            soothe_config=config,
        )

    assert "at most 50 words" in invoke.await_args.args[1][0].content
    assert "at most 500 characters" in invoke.await_args.args[1][0].content


@pytest.mark.asyncio
async def test_summarize_step_completion_report_defaults_to_10k_chars() -> None:
    invoke = AsyncMock(return_value=_output())
    with patch(_BOUNDARY, new=invoke):
        await summarize_step_completion_report(
            human_content="EXECUTION TASK:\ndo work",
            ai_content="done",
            fast_model=MagicMock(),
        )

    assert "at most 10000 characters" in invoke.await_args.args[1][0].content


@pytest.mark.asyncio
async def test_summarize_step_completion_report_empty_pair_returns_none() -> None:
    invoke = AsyncMock()
    with patch(_BOUNDARY, new=invoke):
        result = await summarize_step_completion_report(
            human_content="",
            ai_content="",
            fast_model=MagicMock(),
            max_words=50,
        )

    assert result is None
    invoke.assert_not_called()


@pytest.mark.asyncio
async def test_summarize_step_completion_report_llm_failure_returns_none() -> None:
    with patch(_BOUNDARY, new=AsyncMock(side_effect=RuntimeError("boom"))):
        result = await summarize_step_completion_report(
            human_content="EXECUTION TASK:\ndo work",
            ai_content="done",
            fast_model=MagicMock(),
            max_words=50,
        )

    assert result is None


# ── Executor-level kind gating ────────────────────────────────


def _make_executor() -> Executor:
    config = MagicMock()
    config.agent.loop.step_completion_report_max_words = 50
    return Executor(MagicMock(), fast_model=MagicMock(), config=config)


def _step_result(step_id: str) -> _ExecuteStepResult:
    return _ExecuteStepResult(
        step_result=StepExecutionRecord(
            step_id=step_id,
            success=True,
            duration_ms=9000,
            thread_id="thread-1",
            tool_call_count=1,
        ),
        messages=[AIMessage(content="Coverage verdict recorded (complete).")],
    )


@pytest.mark.asyncio
async def test_executor_skips_summary_for_eval_steps() -> None:
    """kind="eval" steps skip the structured call: the coverage_verdict
    already is the cognition line, and the call sits on the critical path
    between steps."""
    executor = _make_executor()
    step = StepAction(
        id="EVAL-01",
        description="Evaluate user-goal coverage",
        full_description="Assess whether the ORIGINAL USER GOAL is fully achieved.",
        kind="eval",
    )

    invoke = AsyncMock()
    with patch(_BOUNDARY, new=invoke):
        output = await executor._summarize_step_completion_report(
            step, _step_result("EVAL-01"), MagicMock()
        )

    assert output is None
    invoke.assert_not_called()


@pytest.mark.asyncio
async def test_executor_summarizes_action_steps_with_tools() -> None:
    """Negative control: an action step with the same shape goes to the LLM."""
    executor = _make_executor()
    executor._compose_execute_step_envelope = lambda step, **_: "EXECUTION TASK:\nDo the work"
    step = StepAction(
        id="ACT-01",
        description="Do the work",
        full_description="Do the work described.",
        kind="action",
    )

    invoke = AsyncMock(return_value=_output(report="Edited handler.py; verify_finally green."))
    with patch(_BOUNDARY, new=invoke):
        output = await executor._summarize_step_completion_report(
            step, _step_result("ACT-01"), MagicMock()
        )

    assert output is not None
    assert output.summary == "I finished reviewing the API docs."
    assert output.report == "Edited handler.py; verify_finally green."
    invoke.assert_awaited_once()
