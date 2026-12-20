"""Single evidence-driven gate for coverage Eval invocation.

Replaces the complexity-keyed decision tree with one chain: deterministic
short-circuits, hard evidence, then the TypeSafe/LLM decision over a
structured evidence bundle. Also owns PCE signal semantics and stagnation
detection so triggering evidence always reaches the auditor.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import TYPE_CHECKING, Any

from soothe_nano.protocols.routing import TaskComplexity

from soothe.context.models import AUDIT_REQUIRING_SIGNAL_KINDS, GOAL_LIKELY_COMPLETE_AUDIT_BAR

if TYPE_CHECKING:
    from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext

logger = logging.getLogger(__name__)

# Section header for untrusted PCE monitor signals, shared by every audit
# prompt that appends them (Eval envelope, Eval-required decision).
PCE_SIGNALS_HEADER = "PCE COVERAGE SIGNALS (untrusted, from the loop monitor):"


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


def _current_round_action_ids(goal: Any) -> set[str]:
    """Action ids whose close reports belong to the current Eval round.

    A report is current when its step descends from the latest Eval — the round
    that Eval spawned. Before the latest Eval spawns a round, the wave it is
    auditing stays current: that is the evidence the boundary audit must see,
    including a first wave created before any Eval existed. Steps from
    superseded Eval rounds are stale.

    `plan_iteration` alone cannot express this: an Eval is stamped one above
    the wave it audits while its continuation steps inherit the Eval's own
    iteration, so a numeric boundary both drops fresh exits and re-counts
    stale ones. The audited wave is found by stepping back to the preceding
    Eval, whose round is the one the newest Eval is auditing.
    """
    nodes = list(goal.steps.nodes.values())
    eval_nodes = sorted((n for n in nodes if n.kind == "eval"), key=lambda n: n.plan_iteration)
    parent_by_id = {n.id: n.parent_step_id for n in nodes}

    def descended_from(node: Any, ancestor_id: str) -> bool:
        seen: set[str] = set()
        current = node.parent_step_id
        while current and current not in seen:
            if current == ancestor_id:
                return True
            seen.add(current)
            current = parent_by_id.get(current)
        return False

    while eval_nodes:
        latest = eval_nodes.pop()
        current = {n.id for n in nodes if n.kind == "action" and descended_from(n, latest.id)}
        if current:
            return current
    # No Eval has spawned a round: every action belongs to the first wave.
    return {n.id for n in nodes if n.kind == "action"}


def build_evidence(goal: Any, task_complexity: str | None = None) -> dict[str, Any]:
    """Structured coverage evidence extracted from the persisted goal DAG.

    Every field is a count or boolean derived from structured step,
    close-report, and signal state — no content heuristics.

    `early_exit_count` / `deferred_item_count` count only the close reports
    of the current Eval round, traced through `parent_step_id` lineage rather
    than a numeric `plan_iteration` window. Cumulative counts never decayed, so
    one early exit hard-forced an audit at every later boundary and the
    stagnation guard never fired. New early exits still hard-trigger;
    older evidence stays in the envelope for the decision chain to read.
    """
    action_nodes = [n for n in goal.steps.nodes.values() if n.kind == "action"]
    completed = [n for n in action_nodes if n.status == "completed"]
    close_reports = [n.close_report for n in completed if n.close_report is not None]
    signals = _unconsumed_signals(goal)
    latest = signals[-1] if signals else None
    audit_signal_list = list(audit_signals(goal))
    leaves = [
        n for n in completed if not any(child.parent_step_id == n.id for child in action_nodes)
    ]
    eval_iterations = [n.plan_iteration for n in goal.steps.nodes.values() if n.kind == "eval"]
    window_ids = _current_round_action_ids(goal)
    windowed_reports = [
        n.close_report for n in completed if n.close_report is not None and n.id in window_ids
    ]
    # The scan results ride on the bundle so `_clean_evidence` and the
    # decision chain reuse them instead of rescanning between two checks that
    # cannot mutate in between (signals are consumed only at the end).
    return {
        "unconsumed_signal_list": signals,
        "audit_signal_list": audit_signal_list,
        "task_complexity": task_complexity,
        "structural_eval_required": bool(goal.steps.eval_required()),
        "action_count": len(action_nodes),
        "used_decompose": any(n.status == "decomposed" for n in action_nodes),
        "completed_leaf_count": len(leaves),
        "close_report_count": len(close_reports),
        "goal_portion_complete_all": bool(close_reports)
        and all(r.goal_portion_complete for r in close_reports),
        "early_exit_count": sum(1 for r in windowed_reports if r.early_exit),
        # IG-845: close reports whose structured assessment could not run
        # (fast model unavailable / structured call failed). Untrusted: neither
        # completion nor early-exit evidence; the decision chain sees the count.
        "unassessed_close_report_count": sum(
            1 for r in windowed_reports if getattr(r, "assessment_unavailable", False)
        ),
        "deferred_item_count": sum(len(r.deferred_items) for r in windowed_reports),
        "recommendation_count": sum(len(r.recommendations) for r in close_reports),
        "tool_call_count_total": sum(
            (n.execution.tool_call_count if n.execution else 0) for n in completed
        ),
        "expected_output_specified_count": sum(1 for n in completed if bool(n.expected_output)),
        "pce_signal_kinds": [s.kind for s in signals],
        "latest_signal_kind": latest.kind if latest is not None else None,
        "latest_signal_confidence": latest.confidence if latest is not None else None,
        "audit_signal_count": len(audit_signal_list),
        "eval_round_count": len(eval_iterations),
    }


def _clean_evidence(goal: Any, evidence: dict[str, Any]) -> bool:
    """Whether deterministic evidence is strong enough to skip the audit."""
    if evidence["audit_signal_count"] or evidence["structural_eval_required"]:
        return False
    if not evidence["close_report_count"] or not evidence["goal_portion_complete_all"]:
        return False
    if (
        evidence["early_exit_count"]
        or evidence["deferred_item_count"]
        or evidence.get("unassessed_close_report_count", 0)
    ):
        return False
    return any(
        s.kind == "goal_likely_complete" and s.confidence >= GOAL_LIKELY_COMPLETE_AUDIT_BAR
        for s in evidence.get("unconsumed_signal_list") or ()
    )


_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "task_complexity",
    "action_count",
    "used_decompose",
    "completed_leaf_count",
    "close_report_count",
    "goal_portion_complete_all",
    "early_exit_count",
    "unassessed_close_report_count",
    "deferred_item_count",
    "recommendation_count",
    "tool_call_count_total",
    "expected_output_specified_count",
)
"""Work-evidence fields the stagnation guard compares.

Signal fields are excluded: audit-forcing signals short-circuit earlier, and
consumption between boundaries would make an unchanged round look different.
"""


def evidence_fingerprint(evidence: dict[str, Any]) -> str:
    """Stable fingerprint of the work evidence an audit round would see."""
    projection = {field: evidence.get(field) for field in _FINGERPRINT_FIELDS}
    return hashlib.sha256(json.dumps(projection, sort_keys=True, default=str).encode()).hexdigest()


def _stagnated(evidence: dict[str, Any], latest: Any) -> bool:
    """True when a re-audit would see exactly the evidence the last Eval saw."""
    recorded = latest.execution.outcome if latest.execution is not None else None
    if not isinstance(recorded, dict):
        return False
    recorded_fingerprint = recorded.get("evidence_fingerprint")
    if not isinstance(recorded_fingerprint, str):
        return False
    return recorded_fingerprint == evidence_fingerprint(evidence)


def task_complexity(ctx: LoopRuntimeContext) -> str | None:
    routing = getattr(ctx.loop_state, "routing_classification", None)
    value = getattr(routing, "task_complexity", None)
    return str(getattr(value, "value", value)) if value is not None else None


async def decide_coverage_eval(
    ctx: LoopRuntimeContext,
    goal: Any,
    user_goal: str,
    latest: Any,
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
        human_directive_ids: IDs of human directives in the envelope whose
            acknowledgement a complete verdict still owes.

    Returns:
        `False` to finalize, `True` to insert the Eval, or `"stagnated"`
        when no new evidence exists since the last Eval.
    """
    from soothe.sloop.eval.eval_decision import decide_eval_required

    complexity = task_complexity(ctx)
    evidence = build_evidence(goal, complexity)
    # The bundle carries the scan results (no rescan between the checks —
    # nothing mutates the goal until signals are consumed at the end).
    signals = evidence["unconsumed_signal_list"]

    def _skip_and_consume() -> bool:
        """Single owner of the skip-with-consumption side effects.

        Every `False` branch whose reason means "the signals were weighed and
        answered" (clean evidence, explicit LLM decision) consumes the spent
        signals and flushes the deferred save — previously spelled at both
        branches, so a third skip path could easily miss one.
        """
        consume_signals(goal, "root_eval", signals)
        ctx.ce.defer_save()
        return False

    if complexity == TaskComplexity.MINIMAL.value:
        logger.info("[coverage_gate] minimal task; skip Eval")
        return False
    if _is_toolless_single_leaf(goal):
        logger.info("[coverage_gate] toolless single leaf; skip Eval")
        return False
    if _clean_evidence(goal, evidence) and not human_directive_ids:
        logger.info("[coverage_gate] clean close reports + high-confidence completion; skip Eval")
        return _skip_and_consume()

    hard_evidence = (
        bool(evidence["audit_signal_list"])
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
        if _stagnated(evidence, latest) and not human_directive_ids:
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
        return _skip_and_consume()
    return True


__all__ = [
    "PCE_SIGNALS_HEADER",
    "audit_signals",
    "build_evidence",
    "consume_signals",
    "decide_coverage_eval",
    "evidence_fingerprint",
    "signal_lines",
    "task_complexity",
]
