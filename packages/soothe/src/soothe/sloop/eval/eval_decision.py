"""LLM-structured decision on whether a coverage Eval step is needed."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field
from soothe_nano.llm import ainvoke_structured_traced
from soothe_nano.protocols.routing import TaskComplexity

from soothe.context.models import StepNode

if TYPE_CHECKING:
    from soothe.config import SootheConfig
    from soothe.utils.observability.langfuse import GoalLoopTrace

logger = logging.getLogger(__name__)


class EvalDecision(BaseModel):
    """LLM structured decision on whether a coverage Eval step is needed."""

    should_run_eval: bool = Field(
        description=(
            "True if a coverage Eval step should run to audit whether the "
            "original user goal was achieved completely."
        )
    )
    reasoning: str = Field(
        description="Brief first-person reasoning (I'll … / Let me …).",
    )


def _fail_safe_decision(reason: str = "eval decision unavailable") -> EvalDecision:
    """Fail-safe: when the LLM call fails, require Eval (never skip silently)."""
    return EvalDecision(should_run_eval=True, reasoning=reason)


def _step_history_table(nodes: list[StepNode]) -> str:
    """Render a compact step history table for the decision prompt.

    Uses the shared compact outcome renderer (final answer preview, last
    non-bookkeeping action tool, landed evidence) instead of dumping the full
    outcome dict — full briefs/prior-AI tails are token noise here.
    """
    from soothe.sloop.eval.outcome_preview import render_outcome_parts

    rows: list[str] = []
    for node in nodes:
        close = node.close_report.model_dump() if node.close_report is not None else None
        close_text = f"close_report={close or '(none)'}"
        if node.close_report is not None and getattr(
            node.close_report, "assessment_unavailable", False
        ):
            close_text += " [UNTRUSTED: assessment unavailable]"
        outcome = node.execution.outcome if node.execution is not None else None
        if isinstance(outcome, dict):
            outcome_text = (
                "{"
                + ", ".join(render_outcome_parts(outcome, preview_cap=240, include_error=True))
                + "}"
            )
        else:
            outcome_text = "(none)"
        rows.append(
            f"- {node.id} kind={node.kind} status={node.status}: {node.description}\n"
            f"  expected={node.expected_output or '(unspecified)'}\n"
            f"  {close_text}\n"
            f"  outcome={outcome_text}"
        )
    return "\n".join(rows)


async def _classify_eval_coverage(
    *,
    user_goal: str,
    step_history_table: str,
    task_complexity: str | None,
    evidence: dict[str, Any] | None = None,
    pce_evidence: list[str] | None = None,
    soothe_config: SootheConfig | None,
) -> bool | None:
    """Try the TypeSafe coverage verdict; never raises, never blocks."""
    try:
        from soothe.sloop.eval.typesafe_eval_decision import decide_eval_coverage_typesafe
    except Exception:  # noqa: BLE001 — optional dependency
        return None
    try:
        return await decide_eval_coverage_typesafe(
            user_goal=user_goal,
            step_history_table=step_history_table,
            task_complexity=task_complexity,
            evidence=evidence,
            pce_evidence=pce_evidence,
            soothe_config=soothe_config,
        )
    except Exception:  # noqa: BLE001 — fall back on any classifier failure
        logger.debug("TypeSafe coverage decision failed; using LLM path", exc_info=True)
        return None


async def decide_eval_required(
    *,
    fast_model: Any,
    user_goal: str,
    step_history: list[StepNode],
    task_complexity: TaskComplexity | None,
    soothe_config: SootheConfig | None = None,
    goal_trace: GoalLoopTrace | None = None,
    pce_evidence: list[str] | None = None,
    evidence: dict[str, Any] | None = None,
) -> EvalDecision:
    """Decide whether a coverage Eval step should run.

    MINIMAL short-circuits to skip; any failure fails safe to run Eval.

    Args:
        pce_evidence: Unconsumed PCE monitor signal lines rendered as
            untrusted evidence. Passed to the typesafe
            classifier state and the LLM prompt; never a hard trigger.
        evidence: Structured coverage evidence bundle from the coverage gate;
            passed to the classifier state and the LLM prompt.
    """
    complexity_value = (
        getattr(task_complexity, "value", task_complexity)
        if task_complexity is not None
        else "unknown"
    )

    # MINIMAL never needs Eval — skip the LLM call entirely.
    if task_complexity == TaskComplexity.MINIMAL:
        return EvalDecision(
            should_run_eval=False,
            reasoning="Minimal task; no coverage audit needed.",
        )

    if fast_model is None:
        return _fail_safe_decision("No fast model available; requiring Eval")

    # TypeSafe fast path: a trusted categorical verdict answers the coverage
    # question with no LLM round trip. `None` (unavailable, untrusted, or
    # below the suppression bar) falls through to the LLM path unchanged,
    # whose own fail-safe is `should_run_eval=True`.
    classified = await _classify_eval_coverage(
        user_goal=user_goal,
        step_history_table=_step_history_table(step_history),
        task_complexity=complexity_value,
        evidence=evidence,
        pce_evidence=pce_evidence,
        soothe_config=soothe_config,
    )
    if classified is not None:
        if classified:
            return _fail_safe_decision("Classifier: coverage audit warranted")
        return EvalDecision(
            should_run_eval=False,
            reasoning="Classifier: steps already cover the goal.",
        )

    from soothe.prompts import EVAL_DECISION_SYSTEM

    system = EVAL_DECISION_SYSTEM
    human = (
        f"ORIGINAL USER GOAL:\n{user_goal or '(unspecified)'}\n\n"
        f"TASK COMPLEXITY: {complexity_value}\n\n"
        f"INTRA-GOAL STEP HISTORY:\n{_step_history_table(step_history)}"
    )
    if evidence:
        human += "\n\nSTRUCTURED COVERAGE EVIDENCE:\n" + json.dumps(
            evidence, sort_keys=True, default=str
        )
    if pce_evidence:
        human += "\n\nPCE COVERAGE SIGNALS (untrusted, from the loop monitor):\n" + "\n".join(
            pce_evidence
        )
    try:
        data = await ainvoke_structured_traced(
            fast_model,
            [SystemMessage(content=system), HumanMessage(content=human)],
            json_schema=EvalDecision.model_json_schema(),
            schema_name="EvalDecision",
            strict=True,
            soothe_config=soothe_config,
            purpose="decide_eval_required",
            component="sloop.eval.eval_decision",
            phase="root_eval",
            goal_trace=goal_trace,
        )
        return EvalDecision.model_validate(data)
    except Exception:
        logger.warning(
            "Eval decision LLM call failed; requiring Eval (fail-safe)",
            exc_info=True,
        )
        return _fail_safe_decision("LLM call failed; requiring Eval")


__all__ = ["EvalDecision", "decide_eval_required"]
