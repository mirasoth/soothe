"""RailJobState payload round-trip.

`state_to_payload` / `state_from_payload` are the single write/read pair for
rail-job state persistence. Adding a dataclass field but missing either side
silently dropped state before — this test turns that red.
"""

from __future__ import annotations

import dataclasses

from soothe.rails.builtins_exec import (
    GoalAnnotation,
    RailJobState,
    state_from_payload,
    state_to_payload,
)


def _rich_state() -> RailJobState:
    state = RailJobState(
        job_id="job-1234",
        rail_id="research",
        rail_version="1.2",
        annotations={
            "g1": GoalAnnotation(
                tags=["implementation", "slice:api"],
                branch_id="job/1234/api",
                branch_status="conflict",
                role="maker",
            ),
        },
        scout_count=4,
        decompose_plan=[{"description": "d", "tags": ["exploration"], "role": "scout"}],
        max_slices=16,
        wave_slices=["core", "api"],
        spawned_slices={"api": "g1"},
        job_branch="job/1234/_base",
        base_branch="main",
        wave_plan_source_path="/tmp/wp.json",
        worktree_recycle_on_merge=False,
        fanout_enabled=True,
        require_plan=True,
        engine_max_parallel_goals=8,
        feedback_round=2,
        max_feedback_rounds=5,
        acceptance_met=True,
        verb_overrides={"review": {"tags": ["custom"]}},
        last_pause_clarify={"reason": "r"},
        step_mode=True,
    )
    state.suspended = True
    state.completed = True
    state.wave_index = 3
    return state


def _assert_dataclasses_equal(a: RailJobState, b: RailJobState) -> None:
    for field in dataclasses.fields(RailJobState):
        va, vb = getattr(a, field.name), getattr(b, field.name)
        assert va == vb, f"{field.name}: {va!r} != {vb!r}"


def test_roundtrip_preserves_every_field() -> None:
    state = _rich_state()
    restored = state_from_payload(state_to_payload(state), state.job_id)
    _assert_dataclasses_equal(state, restored)


def test_legacy_max_waves_alias_loads_as_max_slices() -> None:
    state = _rich_state()
    payload = state_to_payload(state)
    del payload["max_slices"]
    payload["max_waves"] = 12
    restored = state_from_payload(payload, state.job_id)
    assert restored.max_slices == 12


def test_defaults_roundtrip_through_minimal_payload() -> None:
    state = RailJobState(job_id="job-min", rail_id="research", rail_version="1")
    restored = state_from_payload(state_to_payload(state), "job-min")
    _assert_dataclasses_equal(state, restored)
