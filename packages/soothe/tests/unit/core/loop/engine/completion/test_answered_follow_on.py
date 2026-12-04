"""Tests for the ask-verdict follow-on mint in goal completion (loop d03a).

The minted handoff is self-contained — origin goal text plus one Q&A block
per answer — and carries `origin_mode` (the producing goal's mode) for the
client bar's mode-faithful default.
"""

from __future__ import annotations

from types import SimpleNamespace

from soothe.sloop.stations.completion.finalize import _answered_follow_on

_ANSWER_BLOCK_HEADER = (
    "Clarification answered by the operator mid-goal (apply these decisions; do not re-ask):"
)


def test_no_stash_mints_nothing() -> None:
    """A turn that consumed no parked clarification mints no follow-on."""
    ctx = SimpleNamespace(clarification_handoff_answer=None)
    assert _answered_follow_on(ctx) is None


def test_stashed_answer_mints_user_confirmed_handoff() -> None:
    """The handoff prompt is origin goal + Q&A block, not the bare answer."""
    ctx = SimpleNamespace(
        loop_state=SimpleNamespace(goal_user_submission=None, goal="Ship the dashboard"),
        clarification_handoff_answer={
            "questions": ["How should I proceed?"],
            "answers": ["Approve & implement (Recommended)"],
        },
    )
    follow_on = _answered_follow_on(ctx)
    assert follow_on is not None
    assert follow_on.kind == "exec"
    assert follow_on.goal_prompt == (
        "Ship the dashboard\n\n"
        f"{_ANSWER_BLOCK_HEADER}\n"
        "Q: How should I proceed?\n"
        "A: Approve & implement (Recommended)"
    )
    assert follow_on.confirmation == "user"
    assert follow_on.interaction_mode == "agent"
    assert follow_on.plan_path is None
    assert follow_on.follow_on_id.startswith("fol_")


def test_origin_mode_defaults_to_agent_and_accepts_ask() -> None:
    """The producing goal's mode is carried for the client bar default."""
    ctx = SimpleNamespace(
        loop_state=SimpleNamespace(goal_user_submission=None, goal="g"),
        clarification_handoff_answer={"questions": ["q"], "answers": ["a"]},
    )
    assert _answered_follow_on(ctx).origin_mode == "agent"
    assert _answered_follow_on(ctx, interaction_mode="ask").origin_mode == "ask"
    assert _answered_follow_on(ctx, interaction_mode="bogus").origin_mode == "agent"


def test_multi_answer_prompts_carry_one_block_per_answer() -> None:
    ctx = SimpleNamespace(
        loop_state=SimpleNamespace(goal_user_submission=None, goal="g"),
        clarification_handoff_answer={
            "questions": ["q1", "q2"],
            "answers": ["first", "second"],
        },
    )
    follow_on = _answered_follow_on(ctx)
    assert follow_on is not None
    assert follow_on.goal_prompt == (
        f"g\n\n{_ANSWER_BLOCK_HEADER}\nQ: q1\nA: first\nQ: q2\nA: second"
    )


def test_missing_origin_text_keeps_the_answer_block_alone() -> None:
    """No resolvable origin goal (or none on the state) — block only."""
    ctx = SimpleNamespace(
        clarification_handoff_answer={"questions": ["q"], "answers": ["a"]},
    )
    follow_on = _answered_follow_on(ctx)
    assert follow_on is not None
    assert follow_on.goal_prompt == f"{_ANSWER_BLOCK_HEADER}\nQ: q\nA: a"


def test_missing_question_uses_the_unrecorded_marker() -> None:
    ctx = SimpleNamespace(
        loop_state=SimpleNamespace(goal_user_submission=None, goal="g"),
        clarification_handoff_answer={"questions": [], "answers": ["a"]},
    )
    follow_on = _answered_follow_on(ctx)
    assert follow_on is not None
    assert "Q: (unrecorded question)\nA: a" in follow_on.goal_prompt


def test_blank_answers_mint_nothing() -> None:
    """Whitespace-only answers carry no directive — no handoff."""
    ctx = SimpleNamespace(
        loop_state=SimpleNamespace(goal_user_submission=None, goal="g"),
        clarification_handoff_answer={"questions": ["q"], "answers": ["", "  "]},
    )
    assert _answered_follow_on(ctx) is None
