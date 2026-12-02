"""Tests for the ask-verdict follow-on mint in goal completion (loop d03a)."""

from __future__ import annotations

from types import SimpleNamespace

from soothe.sloop.stations.completion.finalize import _answered_follow_on


def test_no_stash_mints_nothing() -> None:
    """A turn that consumed no parked clarification mints no follow-on."""
    ctx = SimpleNamespace(clarification_handoff_answer=None)
    assert _answered_follow_on(ctx) is None


def test_stashed_answer_mints_user_confirmed_handoff() -> None:
    """The literal operator answer becomes the goal prompt of the handoff."""
    ctx = SimpleNamespace(
        clarification_handoff_answer={
            "questions": ["How should I proceed?"],
            "answers": ["Approve & implement (Recommended)"],
        }
    )
    follow_on = _answered_follow_on(ctx)
    assert follow_on is not None
    assert follow_on.kind == "exec"
    assert follow_on.goal_prompt == "Approve & implement (Recommended)"
    assert follow_on.confirmation == "user"
    assert follow_on.interaction_mode == "agent"
    assert follow_on.plan_path is None
    assert follow_on.follow_on_id.startswith("fol_")


def test_multi_answer_prompts_are_joined() -> None:
    ctx = SimpleNamespace(
        clarification_handoff_answer={
            "questions": ["q1", "q2"],
            "answers": ["first", "second"],
        }
    )
    follow_on = _answered_follow_on(ctx)
    assert follow_on is not None
    assert follow_on.goal_prompt == "first\nsecond"


def test_blank_answers_mint_nothing() -> None:
    """Whitespace-only answers carry no directive — no handoff."""
    ctx = SimpleNamespace(clarification_handoff_answer={"questions": ["q"], "answers": ["", "  "]})
    assert _answered_follow_on(ctx) is None
