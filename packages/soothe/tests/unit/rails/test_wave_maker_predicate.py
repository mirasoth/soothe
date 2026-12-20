"""Wave-maker membership: annotation tags ∪ CE `rail_tags` after a restart."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from soothe.rails.builtins_exec import GoalAnnotation, RailJobState
from soothe.rails.interpreter import LoopRailInterpreter, RailEvent


@dataclass
class _Goal:
    """Minimal CE goal shape the interpreter reads."""

    id: str
    status: str = "pending"
    rail_tags: list[str] = field(default_factory=list)
    branch_status: str | None = None
    retry_count: int = 0
    findings: list[str] = field(default_factory=list)
    maturity: dict[str, Any] | None = None


class _FakeBuiltins:
    def __init__(
        self,
        *,
        goals: list[_Goal],
        tags_by_goal: dict[str, list[str]],
        state: RailJobState | None,
    ) -> None:
        self._goals = goals
        self._tags = tags_by_goal
        self._state = state

    async def descendant_goals(self, job_id: str) -> list[_Goal]:
        return list(self._goals)

    async def tags_by_goal(self, job_id: str) -> dict[str, list[str]]:
        return {gid: list(tags) for gid, tags in self._tags.items()}

    async def ensure_trigger_tags(self, job_id: str, goal_id: str) -> list[str]:
        return []

    async def job_state(self, job_id: str) -> RailJobState | None:
        return self._state

    def has_ready_unspawned_slices(self, job_id: str) -> bool:
        return False

    def unmerged_maker_ids(self, job_id: str) -> list[str]:
        return []

    def resolve_inflight_for_maker(self, job_id: str, maker_id: str) -> None:
        return None

    def is_wave_plan_ready(self, job_id: str) -> bool:
        return True


class _FakeCE:
    def __init__(self, goals: list[_Goal]) -> None:
        self._goals = goals
        self._dag = SimpleNamespace(
            get_goal=lambda gid: next((g for g in goals if g.id == gid), None)
        )

    async def get_goal(self, job_id: str) -> _Goal | None:
        return next((g for g in self._goals if g.id == job_id), None)


def _interpreter(
    *,
    goals: list[_Goal],
    tags_by_goal: dict[str, list[str]],
    annotations: dict[str, GoalAnnotation] | None = None,
) -> LoopRailInterpreter:
    state = RailJobState(
        job_id="J1",
        rail_id="impl",
        rail_version="1",
        annotations=dict(annotations or {}),
    )
    interp = LoopRailInterpreter.__new__(LoopRailInterpreter)
    interp._ce = _FakeCE(goals)  # type: ignore[assignment]
    interp._builtins = _FakeBuiltins(  # type: ignore[assignment]
        goals=goals, tags_by_goal=tags_by_goal, state=state
    )
    return interp


async def _implementation_ids(interp: LoopRailInterpreter) -> list[str]:
    inputs = await interp._gather_guard_inputs(
        RailEvent(name="dag_idle", job_id="J1", goal_id=None), None
    )
    return list(inputs.structural.implementation_goal_ids)


@pytest.mark.asyncio
async def test_ce_only_tags_keep_a_maker_after_restart() -> None:
    """An annotation that lost its tags still counts via CE `rail_tags`."""
    interp = _interpreter(
        goals=[_Goal(id="g1", rail_tags=["implementation"], branch_status="active")],
        tags_by_goal={"g1": ["implementation"]},
        annotations={"g1": GoalAnnotation(tags=[])},
    )

    assert await _implementation_ids(interp) == ["g1"]


@pytest.mark.asyncio
async def test_ce_only_feedback_tag_excludes_a_maker() -> None:
    interp = _interpreter(
        goals=[_Goal(id="g1", rail_tags=["implementation", "feedback"])],
        tags_by_goal={"g1": ["implementation", "feedback"]},
        annotations={"g1": GoalAnnotation(tags=["implementation"])},
    )

    assert await _implementation_ids(interp) == []


@pytest.mark.asyncio
async def test_annotation_branch_status_prunes_a_ce_tagged_maker() -> None:
    interp = _interpreter(
        goals=[_Goal(id="g1", rail_tags=["implementation"], branch_status="active")],
        tags_by_goal={"g1": ["implementation"]},
        annotations={"g1": GoalAnnotation(tags=["implementation"], branch_status="pruned")},
    )

    assert await _implementation_ids(interp) == []


@pytest.mark.asyncio
async def test_ce_branch_status_prunes_without_an_annotation() -> None:
    interp = _interpreter(
        goals=[_Goal(id="g1", rail_tags=["implementation"], branch_status="pruned")],
        tags_by_goal={"g1": ["implementation"]},
    )

    assert await _implementation_ids(interp) == []
