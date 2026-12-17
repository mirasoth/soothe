"""Structured action-thread close assessment for Eval triggering."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from langchain_core.messages import HumanMessage, SystemMessage
from soothe_nano.llm import ainvoke_structured_traced

from soothe.context.models import StepCloseReport

if TYPE_CHECKING:
    from soothe.config import SootheConfig

logger = logging.getLogger(__name__)

# Total wall-clock budget for the close-assessment structured call. The
# assessment is advisory (a fail-closed fallback exists); it must never hold
# the loop hostage behind a slow thinking model.
_ASSESS_DEADLINE_S = 120.0

# IG-843: bound the per-segment outcome preview rendered into the close
# assessment prompt so multi-pause steps cannot inflate the structured call.
_SEGMENT_PREVIEW_CAP = 400
_MAX_RENDERED_SEGMENTS = 4


def _segment_outcome_preview(outcome: dict[str, Any] | None) -> str:
    """Compact one-line preview of a paused segment's outcome.

    Structured fields only (tool name / completed count / output summary) —
    no content heuristics, no full briefs.
    """
    if not isinstance(outcome, dict):
        return "(no outcome)"
    tool_name = outcome.get("tool_name") or outcome.get("type") or "unknown"
    parts = [f"last_tool={tool_name}"]
    tools_completed = outcome.get("tools_completed")
    if isinstance(tools_completed, int):
        parts.append(f"tools_completed={tools_completed}")
    summary = outcome.get("output_summary")
    text = ""
    if isinstance(summary, dict):
        text = str(summary.get("first") or "")
    elif summary is not None:
        text = str(summary)
    if text:
        joined = " ".join(text.split())
        parts.append(f"output_preview={joined[:_SEGMENT_PREVIEW_CAP]!r}")
    return " ".join(parts)


def accumulate_segment_evidence(
    pause_executions: list[Any],
    *,
    current_tool_calls: int,
    current_subgraph_tool_calls: int,
) -> dict[str, Any] | None:
    """Merge pause-segment snapshots into close-assessment evidence.

    A step that paused on a clarification resumes in a fresh segment;
    without this merge the close assessment sees only the resumed segment
    (loop 9ed4: "User answered: Q…A…" with 263 prior tools invisible).

    Args:
        pause_executions: `StepExecution` snapshots persisted on the StepNode
            by the execute station at each pause.
        current_tool_calls: The resumed segment's main tool call count.
        current_subgraph_tool_calls: The resumed segment's subgraph count.

    Returns:
        A structured evidence dict, or `None` when the step never paused.
    """
    if not pause_executions:
        return None
    paused_tool_calls = sum(int(getattr(e, "tool_call_count", 0) or 0) for e in pause_executions)
    segments: list[dict[str, Any]] = []
    for exec_record in pause_executions[:_MAX_RENDERED_SEGMENTS]:
        segments.append(
            {
                "duration_ms": int(getattr(exec_record, "duration_ms", 0) or 0),
                "tool_call_count": int(getattr(exec_record, "tool_call_count", 0) or 0),
                "outcome_preview": _segment_outcome_preview(getattr(exec_record, "outcome", None)),
            }
        )
    return {
        "pause_count": len(pause_executions),
        "paused_tool_calls": paused_tool_calls,
        "current_segment_tool_calls": current_tool_calls,
        "current_segment_subgraph_tool_calls": current_subgraph_tool_calls,
        "total_tool_calls_across_segments": paused_tool_calls + current_tool_calls,
        "segments": segments,
    }


def _render_segment_evidence(evidence: dict[str, Any]) -> str:
    """Render the merged segment evidence as a prompt section."""
    lines = [
        (
            f"- pause_count={evidence.get('pause_count')} "
            f"paused_tool_calls={evidence.get('paused_tool_calls')} "
            f"current_segment_tool_calls={evidence.get('current_segment_tool_calls')} "
            f"total_tool_calls_across_segments={evidence.get('total_tool_calls_across_segments')}"
        )
    ]
    for i, seg in enumerate(evidence.get("segments") or []):
        lines.append(
            f"  segment {i}: duration_ms={seg.get('duration_ms')} "
            f"tool_call_count={seg.get('tool_call_count')} {seg.get('outcome_preview')}"
        )
    return (
        "ACCUMULATED WORK ACROSS SEGMENTS (this step paused for a clarification "
        "and resumed; the FINAL OUTPUT below is only the resumed segment's tail — "
        "judge completion against this merged evidence):\n" + "\n".join(lines)
    )


def _fail_closed_report() -> StepCloseReport:
    """Require Eval when the structured close assessment is unavailable."""
    return StepCloseReport(goal_portion_complete=False, early_exit=True)


async def assess_step_close(
    *,
    fast_model: Any,
    user_goal: str,
    step_description: str,
    final_output: str,
    outcome_summary: dict[str, Any],
    soothe_config: SootheConfig | None = None,
    goal_trace: Any | None = None,
    segment_evidence: dict[str, Any] | None = None,
) -> StepCloseReport:
    """Return structured evidence of completion versus deferred work."""
    if fast_model is None:
        return _fail_closed_report()
    system = (
        "Assess how an action thread closed relative to the original user goal. "
        "Do not infer from keywords alone. Use the goal, assigned step, final output, "
        "and tool outcome. early_exit is true only when the thread stopped while "
        "necessary assigned or goal work remains. Deferred items are untrusted "
        "candidates; claimed_in_scope records the worker's apparent claim, not approval. "
        "A pause for a user clarification is not itself deferred work: when prior "
        "segments already performed the assigned work, the step is complete regardless "
        "of the pause."
    )
    human = (
        f"ORIGINAL USER GOAL:\n{user_goal or '(unspecified)'}\n\n"
        f"ASSIGNED STEP:\n{step_description}\n\n"
        f"FINAL OUTPUT:\n{final_output or '(none)'}\n\n"
        f"OUTCOME:\n{outcome_summary}"
    )
    if segment_evidence:
        human += "\n\n" + _render_segment_evidence(segment_evidence)
    try:
        data = await ainvoke_structured_traced(
            fast_model,
            [SystemMessage(content=system), HumanMessage(content=human)],
            json_schema=StepCloseReport.model_json_schema(),
            schema_name="StepCloseReport",
            strict=True,
            soothe_config=soothe_config,
            purpose="assess_step_close",
            component="sloop.eval.step_close_report",
            phase="execute_step",
            goal_trace=goal_trace,
            deadline_s=_ASSESS_DEADLINE_S,
        )
        return StepCloseReport.model_validate(data)
    except Exception:
        logger.warning("Step close assessment failed; requiring coverage Eval", exc_info=True)
        return _fail_closed_report()


__all__ = ["accumulate_segment_evidence", "assess_step_close"]
