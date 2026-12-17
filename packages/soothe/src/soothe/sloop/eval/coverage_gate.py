"""Single evidence-driven gate for coverage Eval invocation.

Replaces the complexity-keyed decision tree with one chain: deterministic
short-circuits, hard evidence, then the TypeSafe/LLM decision over a
structured evidence bundle. Also owns PCE signal semantics and stagnation
detection so triggering evidence always reaches the auditor.
"""

from __future__ import annotations

import hashlib
import logging
from typing import TYPE_CHECKING, Any

from soothe_nano.protocols.routing import TaskComplexity

from soothe.context.models import AUDIT_REQUIRING_SIGNAL_KINDS, GOAL_LIKELY_COMPLETE_AUDIT_BAR

if TYPE_CHECKING:
    from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext

logger = logging.getLogger(__name__)


def _unconsumed_signals(goal: Any) -> list[Any]:
    return [s for s in goal.coverage_signals if s.consumed_by is None]


def _is_toolless_single_leaf(goal: Any) -> bool:
    """True when the goal ran as one root leaf with zero tool calls.

    Conversational turns (greetings, identity/meta questions) finish this way;
    there is nothing for a coverage audit to check.
    """
    nodes = list(goal.steps.nodes.values())
    if len(nodes) != 1 or nodes[0].parent_step_id is not None:
        return False
    execution = nodes[0].execution
    return execution is not None and not execution.tool_call_count


def audit_signals(goal: Any) -> list[Any]:
    """Unconsumed PCE signals that force a coverage Eval.

    A newer unconsumed `goal_likely_complete` at or above the audit bar
    suppresses older `stalled` signals: stalled is a silence heuristic and
    the monitor's later verdict supersedes its earlier noise. Suppressed
    signals stay unconsumed so they remain envelope evidence.
    """
    pending = _unconsumed_signals(goal)
    newest_complete_at = max(
        (
            i
            for i, s in enumerate(pending)
            if s.kind == "goal_likely_complete" and s.confidence >= GOAL_LIKELY_COMPLETE_AUDIT_BAR
        ),
        default=-1,
    )
    return [
        s
        for i, s in enumerate(pending)
        if s.kind in AUDIT_REQUIRING_SIGNAL_KINDS
        and not (s.kind == "stalled" and i < newest_complete_at)
    ]


def consume_signals(goal: Any, consumer: str, signals: list[Any]) -> None:
    """Mark signals consumed by an audit consumer (root_eval / eval / finalize)."""
    for signal in signals:
        signal.consumed_by = consumer


def signal_lines(goal: Any, limit: int = 5) -> list[str]:
    """Latest unconsumed signals rendered as untrusted evidence lines."""
    return [
        f"- kind={s.kind} conf={s.confidence:.2f} source={s.source} (untrusted monitor signal)"
        for s in _unconsumed_signals(goal)[-limit:]
    ]


def build_evidence(goal: Any, task_complexity: str | None = None) -> dict[str, Any]:
    """Structured coverage evidence extracted from the persisted goal DAG.

    Every field is a count or boolean derived from structured step,
    close-report, and signal state — no content heuristics.

    `early_exit_count` / `deferred_item_count` count only the close reports
    of steps spawned by the LATEST Eval round (`plan_iteration >=` the newest
    eval node's). Cumulative counts never decayed, so loop 9ed4's round-1
    early exit hard-forced an audit at every later boundary and the
    stagnation guard never fired. New early exits still hard-trigger; older
    evidence stays in the envelope for the decision chain to read.
    """
    action_nodes = [n for n in goal.steps.nodes.values() if n.kind == "action"]
    completed = [n for n in action_nodes if n.status == "completed"]
    close_reports = [n.close_report for n in completed if n.close_report is not None]
    signals = _unconsumed_signals(goal)
    latest = signals[-1] if signals else None
    leaves = [
        n for n in completed if not any(child.parent_step_id == n.id for child in action_nodes)
    ]
    eval_iterations = [n.plan_iteration for n in goal.steps.nodes.values() if n.kind == "eval"]
    window_iteration = max(eval_iterations) if eval_iterations else 0
    windowed_reports = [
        n.close_report
        for n in completed
        if n.close_report is not None and n.plan_iteration >= window_iteration
    ]
    return {
        "task_complexity": task_complexity,
        "structural_eval_required": bool(goal.steps.eval_required()),
        "action_count": len(action_nodes),
        "used_decompose": any(n.status == "decomposed" for n in action_nodes),
        "completed_leaf_count": len(leaves),
        "close_report_count": len(close_reports),
        "goal_portion_complete_all": bool(close_reports)
        and all(r.goal_portion_complete for r in close_reports),
        "early_exit_count": sum(1 for r in windowed_reports if r.early_exit),
        "deferred_item_count": sum(len(r.deferred_items) for r in windowed_reports),
        "recommendation_count": sum(len(r.recommendations) for r in close_reports),
        "tool_call_count_total": sum(
            (n.execution.tool_call_count if n.execution else 0) for n in completed
        ),
        "expected_output_specified_count": sum(1 for n in completed if bool(n.expected_output)),
        "pce_signal_kinds": [s.kind for s in signals],
        "latest_signal_kind": latest.kind if latest is not None else None,
        "latest_signal_confidence": latest.confidence if latest is not None else None,
        "audit_signal_count": len(audit_signals(goal)),
        "eval_round_count": len(eval_iterations),
    }


def _clean_evidence(goal: Any, evidence: dict[str, Any]) -> bool:
    """Whether deterministic evidence is strong enough to skip the audit."""
    if evidence["audit_signal_count"] or evidence["structural_eval_required"]:
        return False
    if not evidence["close_report_count"] or not evidence["goal_portion_complete_all"]:
        return False
    if evidence["early_exit_count"] or evidence["deferred_item_count"]:
        return False
    return any(
        s.kind == "goal_likely_complete" and s.confidence >= GOAL_LIKELY_COMPLETE_AUDIT_BAR
        for s in _unconsumed_signals(goal)
    )


def evidence_fingerprint(envelope: str) -> str:
    """Stable fingerprint of a coverage Eval envelope."""
    return hashlib.sha256(envelope.encode("utf-8")).hexdigest()


def _stagnated(envelope: str, latest: Any) -> bool:
    """True when a re-audit would see exactly the evidence the last Eval saw."""
    recorded = latest.execution.outcome if latest.execution is not None else None
    if not isinstance(recorded, dict):
        return False
    return recorded.get("evidence_fingerprint") == evidence_fingerprint(envelope)


def _task_complexity(ctx: LoopRuntimeContext) -> str | None:
    routing = getattr(ctx.loop_state, "routing_classification", None)
    value = getattr(routing, "task_complexity", None)
    return str(getattr(value, "value", value)) if value is not None else None


async def decide_coverage_eval(
    ctx: LoopRuntimeContext,
    goal: Any,
    user_goal: str,
    latest: Any,
    envelope: str,
    human_directive_ids: list[str] | None = None,
) -> bool | str:
    """Decide whether ROOT_EVAL should insert a coverage Eval.

    One chain for every goal: zero-cost short-circuits, hard structured
    evidence, stagnation guard, then the TypeSafe/LLM decision over the full
    evidence bundle. Signals are consumed only when the audit is skipped so
    the triggering evidence remains in the Eval envelope.

    Args:
        ctx: Loop runtime context carrying config, fast model, and trace.
        goal: CE goal whose `steps` StepDAG is coverage-ready.
        user_goal: Original user goal text.
        latest: Latest Eval StepNode, or None when no Eval has run.
        envelope: The Eval envelope that would be inserted next.
        human_directive_ids: IDs of human directives in the envelope whose
            acknowledgement a complete verdict still owes.

    Returns:
        `False` to finalize, `True` to insert the Eval, or `"stagnated"`
        when no new evidence exists since the last Eval.
    """
    from soothe.sloop.eval.eval_decision import decide_eval_required

    complexity = _task_complexity(ctx)
    evidence = build_evidence(goal, complexity)
    signals = _unconsumed_signals(goal)

    if complexity == TaskComplexity.MINIMAL.value:
        logger.info("[coverage_gate] minimal task; skip Eval")
        return False
    if _is_toolless_single_leaf(goal):
        logger.info("[coverage_gate] toolless single leaf; skip Eval")
        return False
    if _clean_evidence(goal, evidence) and not human_directive_ids:
        logger.info("[coverage_gate] clean close reports + high-confidence completion; skip Eval")
        consume_signals(goal, "root_eval", signals)
        ctx.ce.defer_save()
        return False

    hard_evidence = (
        bool(audit_signals(goal))
        or evidence["early_exit_count"] > 0
        or evidence["deferred_item_count"] > 0
        or bool(human_directive_ids)
    )
    if hard_evidence:
        logger.info(
            "[coverage_gate] structured gap evidence; run Eval (human directives=%s)",
            human_directive_ids or [],
        )
        return True

    if latest is not None and latest.status == "completed":
        if _stagnated(envelope, latest) and not human_directive_ids:
            return "stagnated"
        # A completed Eval without a binding verdict is itself evidence that
        # coverage is unresolved; the decision chain still owns the choice.

    decision = await decide_eval_required(
        fast_model=getattr(ctx.strange_loop, "_fast_llm", None),
        user_goal=user_goal,
        step_history=list(goal.steps.nodes.values()),
        task_complexity=complexity,
        soothe_config=ctx.strange_loop.config,
        goal_trace=ctx.goal_trace,
        pce_evidence=signal_lines(goal),
        evidence=evidence,
    )
    logger.info(
        "[coverage_gate] decision should_run=%s reasoning=%s",
        decision.should_run_eval,
        decision.reasoning,
    )
    if not decision.should_run_eval:
        consume_signals(goal, "root_eval", signals)
        ctx.ce.defer_save()
        return False
    return True


__all__ = [
    "audit_signals",
    "build_evidence",
    "consume_signals",
    "decide_coverage_eval",
    "evidence_fingerprint",
    "signal_lines",
]
