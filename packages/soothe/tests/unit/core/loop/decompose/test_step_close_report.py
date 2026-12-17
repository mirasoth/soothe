"""Safety fallbacks for structured action close assessment."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from soothe.context.models import StepCloseReport, StepExecution
from soothe.sloop.eval.step_close_report import (
    _ASSESS_DEADLINE_S,
    accumulate_segment_evidence,
    assess_step_close,
)


@pytest.mark.asyncio
async def test_missing_fast_model_marks_report_unassessed(caplog) -> None:
    """IG-845: unavailable assessment must not fabricate ``early_exit=True``."""
    with caplog.at_level("WARNING"):
        report = await assess_step_close(
            fast_model=None,
            user_goal="finish the migration",
            step_description="migrate the database",
            final_output="partial result",
            outcome_summary={},
        )

    assert report.goal_portion_complete is False
    assert report.early_exit is False
    assert report.assessment_unavailable is True
    assert report.requires_eval is False
    assert any("fast model not configured" in rec.message for rec in caplog.records)


def test_step_close_report_schema_requires_semantic_fields() -> None:
    """Required fields let post-validation reject hallucinated payloads."""
    schema = StepCloseReport.model_json_schema()
    assert "goal_portion_complete" in schema["required"]
    assert "early_exit" in schema["required"]


@pytest.mark.asyncio
async def test_assess_forwards_structured_deadline() -> None:
    """The assessment call carries a wall-clock deadline (loop-stall guard)."""
    with (
        patch(
            "soothe.sloop.eval.step_close_report.ainvoke_structured_traced",
            new=AsyncMock(return_value={"goal_portion_complete": True, "early_exit": False}),
        ) as traced,
    ):
        report = await assess_step_close(
            fast_model=object(),
            user_goal="g",
            step_description="s",
            final_output="o",
            outcome_summary={},
        )

    assert report.goal_portion_complete is True
    assert traced.await_args.kwargs["deadline_s"] == _ASSESS_DEADLINE_S


@pytest.mark.asyncio
async def test_assess_marks_unassessed_on_structured_error() -> None:
    with (
        patch(
            "soothe.sloop.eval.step_close_report.ainvoke_structured_traced",
            new=AsyncMock(side_effect=RuntimeError("deadline exceeded")),
        ),
    ):
        report = await assess_step_close(
            fast_model=object(),
            user_goal="g",
            step_description="s",
            final_output="o",
            outcome_summary={},
        )

    assert report.goal_portion_complete is False
    assert report.early_exit is False
    assert report.assessment_unavailable is True


@pytest.mark.asyncio
async def test_model_cannot_forge_assessment_unavailable() -> None:
    """Producer-owned marker is forced false on model-produced reports."""
    with (
        patch(
            "soothe.sloop.eval.step_close_report.ainvoke_structured_traced",
            new=AsyncMock(
                return_value={
                    "goal_portion_complete": True,
                    "early_exit": False,
                    "assessment_unavailable": True,
                }
            ),
        ),
    ):
        report = await assess_step_close(
            fast_model=object(),
            user_goal="g",
            step_description="s",
            final_output="o",
            outcome_summary={},
        )

    assert report.assessment_unavailable is False


def test_segment_preview_prefers_final_answer_tail() -> None:
    """Segment preview uses the final answer (summary last) when present."""
    from soothe.sloop.eval.step_close_report import _segment_outcome_preview

    preview = _segment_outcome_preview(
        {
            "tool_name": "run_command",
            "output_summary": {"first": "opening narration", "last": "all checks passed"},
        }
    )
    assert "all checks passed" in preview
    assert "opening narration" not in preview


def test_segment_preview_skips_bookkeeping_tool_result() -> None:
    from soothe.sloop.eval.step_close_report import _segment_outcome_preview

    preview = _segment_outcome_preview(
        {
            "tool_name": "write_todos",
            "last_action_tool": {
                "tool_name": "edit_file",
                "type": "file_write",
                "success_indicators": {"written": True, "files_written": 1},
                "entities": ["engine.py"],
            },
        }
    )
    assert "last_tool=edit_file" in preview
    assert "files_changed" in preview


# ── IG-843: pause-segment work evidence (loop 9ed4) ──────────────────────


def _pause_execution(tool_calls: int, *, preview_text: str = "wrote engine.py") -> StepExecution:
    return StepExecution(
        duration_ms=1000,
        tool_call_count=tool_calls,
        outcome={
            "tool_name": "edit_file",
            "tools_completed": tool_calls,
            "output_summary": {"first": preview_text, "last": ""},
        },
    )


def test_accumulate_segment_evidence_none_without_pauses() -> None:
    assert (
        accumulate_segment_evidence([], current_tool_calls=1, current_subgraph_tool_calls=0) is None
    )


def test_accumulate_segment_evidence_merges_tool_totals() -> None:
    evidence = accumulate_segment_evidence(
        [_pause_execution(260), _pause_execution(3)],
        current_tool_calls=1,
        current_subgraph_tool_calls=0,
    )
    assert evidence is not None
    assert evidence["pause_count"] == 2
    assert evidence["paused_tool_calls"] == 263
    assert evidence["total_tool_calls_across_segments"] == 264
    assert len(evidence["segments"]) == 2
    assert evidence["segments"][0]["tool_call_count"] == 260
    assert "wrote engine.py" in evidence["segments"][0]["outcome_preview"]


def test_accumulate_segment_evidence_bounds_segments() -> None:
    """Only the most recent segments render; totals keep every pause."""
    pauses = [_pause_execution(i) for i in range(1, 8)]
    evidence = accumulate_segment_evidence(
        pauses, current_tool_calls=0, current_subgraph_tool_calls=0
    )
    assert evidence["pause_count"] == 7
    assert evidence["paused_tool_calls"] == 28
    assert len(evidence["segments"]) == 4


def test_accumulate_segment_evidence_truncates_long_previews() -> None:
    long_text = "x" * 5000
    evidence = accumulate_segment_evidence(
        [_pause_execution(2, preview_text=long_text)],
        current_tool_calls=0,
        current_subgraph_tool_calls=0,
    )
    rendered = evidence["segments"][0]["outcome_preview"]
    assert len(rendered) < 500


@pytest.mark.asyncio
async def test_assess_prompt_renders_merged_segment_evidence() -> None:
    """The assessment prompt must show the accumulated work section."""
    evidence = accumulate_segment_evidence(
        [_pause_execution(260)],
        current_tool_calls=1,
        current_subgraph_tool_calls=0,
    )
    with (
        patch(
            "soothe.sloop.eval.step_close_report.ainvoke_structured_traced",
            new=AsyncMock(return_value={"goal_portion_complete": True, "early_exit": False}),
        ) as traced,
    ):
        await assess_step_close(
            fast_model=object(),
            user_goal="g",
            step_description="s",
            final_output="User answered: Q: cleanse? A: no",
            outcome_summary={},
            segment_evidence=evidence,
        )

    messages = traced.await_args.args[1]
    system_text = messages[0].content
    human_text = messages[1].content
    assert "ACCUMULATED WORK ACROSS SEGMENTS" in human_text
    assert "total_tool_calls_across_segments=261" in human_text
    # The system prompt must tell the assessor a pause is not deferred work.
    assert "pause" in system_text.lower()


@pytest.mark.asyncio
async def test_assess_prompt_omits_section_without_pauses() -> None:
    with (
        patch(
            "soothe.sloop.eval.step_close_report.ainvoke_structured_traced",
            new=AsyncMock(return_value={"goal_portion_complete": True, "early_exit": False}),
        ) as traced,
    ):
        await assess_step_close(
            fast_model=object(),
            user_goal="g",
            step_description="s",
            final_output="o",
            outcome_summary={},
            segment_evidence=None,
        )

    human_text = traced.await_args.args[1][1].content
    assert "ACCUMULATED WORK ACROSS SEGMENTS" not in human_text
