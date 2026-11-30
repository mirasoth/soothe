"""Tests for `plan_decision.total_steps` DAG accounting (IG-SLP-016).

`total_steps` must count every actionable node (pending / active / failed) so
dependency-blocked steps are visible in the reported plan size instead of
appearing only when their dependencies resolve. Decomposed parents,
completed, superseded, and skipped nodes are excluded.
"""

from __future__ import annotations

from soothe.context.models import StepDAG, StepNode
from soothe.sloop.stations.decompose.dispatch import open_step_count


def _node(step_id: str, status: str, deps: list[str] | None = None) -> StepNode:
    return StepNode(
        id=step_id,
        description=step_id,
        full_description=step_id,
        status=status,
        dependencies=deps or [],
    )


def _goal_from(nodes: list[StepNode]) -> object:
    class _Goal:
        steps = StepDAG()

    goal = _Goal()
    for node in nodes:
        goal.steps.add_step(node)
    return goal


def test_counts_pending_active_and_failed() -> None:
    goal = _goal_from(
        [
            _node("E-01", "pending"),
            _node("E-02", "active"),
            _node("E-03", "failed"),
        ]
    )
    assert open_step_count(goal) == 3


def test_excludes_terminal_and_decomposed_nodes() -> None:
    goal = _goal_from(
        [
            _node("ROOT-01", "decomposed"),
            _node("E-01", "completed"),
            _node("E-02", "superseded"),
            _node("E-03", "skipped"),
            _node("E-04", "pending"),
        ]
    )
    assert open_step_count(goal) == 1


def test_dependency_blocked_steps_are_counted() -> None:
    """The be7a shape: 2 claimable + 2 blocked on EQM-03, root decomposed."""
    goal = _goal_from(
        [
            _node("KIT-01", "decomposed"),
            _node("EQM-01", "pending", deps=["EQM-03"]),
            _node("EQM-02", "completed"),
            _node("EQM-03", "failed"),
            _node("EQM-04", "pending", deps=["EQM-03"]),
        ]
    )
    assert open_step_count(goal) == 3


def test_empty_dag_is_zero() -> None:
    assert open_step_count(_goal_from([])) == 0
