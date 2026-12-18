"""Coverage-gate PCE signal semantics and envelope rendering.

Semantic gap signals (`coverage_gap` / `runaway_step` / `scope_drift`) are the
only hard audit triggers; a newer high-confidence `goal_likely_complete`
supersedes older stalled noise. Silence heuristics and uncertain signals go to
the evidence-driven decision model instead (see `test_root_eval_soft_gate.py`).
"""

from __future__ import annotations

from typing import Any

from soothe.context.models import CoverageSignal, GoalNode, StepNode
from soothe.sloop.eval.coverage_gate import audit_signals
from soothe.sloop.stations.decompose import root_eval as re_mod


def _goal_with_signal(kind: str, confidence: float, **signal_kwargs: Any) -> GoalNode:
    goal = GoalNode(description="finish the work", status="active")
    step = StepNode(id="S1", description="single big leaf", status="completed")
    goal.steps.nodes[step.id] = step
    goal.coverage_signals.append(
        CoverageSignal(goal_id=goal.id, kind=kind, confidence=confidence, **signal_kwargs)
    )
    return goal


def test_audit_requiring_kinds_force_audit():
    for kind in ("coverage_gap", "runaway_step", "scope_drift"):
        goal = _goal_with_signal(kind, 0.9)
        assert len(audit_signals(goal)) == 1, kind


def test_goal_likely_complete_below_bar_does_not_force():
    goal = _goal_with_signal("goal_likely_complete", 0.7)
    assert audit_signals(goal) == []


def test_goal_likely_complete_at_or_above_bar_does_not_force():
    goal = _goal_with_signal("goal_likely_complete", 0.9)
    assert audit_signals(goal) == []


def test_on_track_never_forces_audit():
    goal = _goal_with_signal("on_track", 0.3)
    assert audit_signals(goal) == []


def test_consumed_signals_are_ignored():
    goal = _goal_with_signal("runaway_step", 0.9, consumed_by="root_eval")
    assert audit_signals(goal) == []


def test_stalled_noise_does_not_force_audit():
    goal = _goal_with_signal("stalled", 0.9)
    assert audit_signals(goal) == []


def test_newer_goal_likely_complete_suppresses_older_stalled():
    """The monitor's later high-confidence completion verdict supersedes an
    earlier stalled heuristic (silence during a long tool call)."""
    goal = GoalNode(description="finish the work", status="active")
    step = StepNode(id="S1", description="single big leaf", status="completed")
    goal.steps.nodes[step.id] = step
    goal.coverage_signals.append(CoverageSignal(goal_id=goal.id, kind="stalled", confidence=0.9))
    goal.coverage_signals.append(
        CoverageSignal(goal_id=goal.id, kind="goal_likely_complete", confidence=0.9)
    )
    assert audit_signals(goal) == []


def test_older_stalled_not_suppressed_by_unrelated_later_signal():
    """A later signal that is not a high-confidence completion does not clear
    the stalled signal from the envelope evidence."""
    goal = GoalNode(description="finish the work", status="active")
    step = StepNode(id="S1", description="single big leaf", status="completed")
    goal.steps.nodes[step.id] = step
    goal.coverage_signals.append(CoverageSignal(goal_id=goal.id, kind="stalled", confidence=0.9))
    goal.coverage_signals.append(CoverageSignal(goal_id=goal.id, kind="on_track", confidence=0.9))
    assert re_mod.signal_lines(goal) == [
        f"- kind={s.kind} conf={s.confidence:.2f} source={s.source} (untrusted monitor signal)"
        for s in goal.coverage_signals
    ]


def test_envelope_appends_unconsumed_signals():
    goal = _goal_with_signal("runaway_step", 0.75)
    nodes = list(goal.steps.nodes.values())
    envelope = re_mod._eval_envelope_with_signals("the goal", nodes, goal)
    assert "PCE COVERAGE SIGNALS" in envelope
    assert "kind=runaway_step conf=0.75" in envelope


def test_envelope_without_signals_is_plain():
    goal = GoalNode(description="x", status="active")
    step = StepNode(id="S1", description="leaf", status="completed")
    goal.steps.nodes[step.id] = step
    nodes = list(goal.steps.nodes.values())
    envelope = re_mod._eval_envelope_with_signals("the goal", nodes, goal)
    assert "PCE COVERAGE SIGNALS" not in envelope


def test_envelope_untrusted_note_builds_on_shared_marker():
    """The envelope's longer untrusted note must extend the shared marker so
    the decision table and the audit envelope never drift apart."""
    from soothe.sloop.eval.outcome_preview import UNTRUSTED_ASSESSMENT_NOTE

    assert re_mod._ENVELOPE_UNTRUSTED_NOTE.startswith(UNTRUSTED_ASSESSMENT_NOTE)
