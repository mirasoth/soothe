"""Schema tests for the unified goal ``FollowOn`` handoff model.

The daemon's follow-on enqueue branch validates mode-shared invariants off
this contract; plan approve (``confirmation="auto"``) and ask verdict
(``confirmation="user"``) producers must both satisfy it.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from soothe.sloop.state.schemas import FollowOn, PlanResult


def test_follow_on_defaults() -> None:
    sig = FollowOn(follow_on_id="fol_abc", goal_prompt="do it")
    assert sig.kind == "exec"
    assert sig.origin_mode == "agent"
    assert sig.confirmation == "auto"
    assert sig.plan_path is None


def test_follow_on_has_no_continuation_mode() -> None:
    """RFC-LOOP-031 D7: the continuation mode is the client's `as_mode`."""
    assert "interaction_mode" not in FollowOn.model_fields
    dumped = FollowOn(follow_on_id="fol_abc", goal_prompt="do it").model_dump(mode="json")
    assert "interaction_mode" not in dumped


def test_follow_on_requires_id_and_prompt() -> None:
    with pytest.raises(ValidationError):
        FollowOn(goal_prompt="do it")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        FollowOn(follow_on_id="fol_abc")  # type: ignore[call-arg]


def test_follow_on_rejects_unknown_confirmation() -> None:
    with pytest.raises(ValidationError):
        FollowOn(follow_on_id="fol_abc", goal_prompt="x", confirmation="yolo")  # type: ignore[arg-type]


def test_plan_result_follow_on_defaults_to_none() -> None:
    pr = PlanResult(
        status="done",
        goal_progress="complete",
        assessment_reasoning="r",
        plan_action="new",
        decision=None,
        next_action="n",
    )
    assert pr.follow_on is None


def test_follow_on_json_round_trip() -> None:
    """The wire event serializes the handoff as a JSON-safe dict."""
    sig = FollowOn(
        follow_on_id="fol_abc",
        goal_prompt="do it",
        plan_path="/ws/plans/p.md",
    )
    dumped = sig.model_dump(mode="json")
    assert dumped["follow_on_id"] == "fol_abc"
    assert dumped["confirmation"] == "auto"
    assert FollowOn.model_validate(dumped) == sig
