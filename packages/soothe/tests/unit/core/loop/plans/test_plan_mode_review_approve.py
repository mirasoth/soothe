"""Regression tests for plan-mode approve → FINALIZE scratch effects (Bug #4).

``handle_plan_mode_review_answer`` routes approve → FINALIZE, and
``node_goal_completion`` requires ``ctx.scratch.plan_result`` (it fatally
errors with "Goal completion reached without plan result" when it is None).
The plan-mode path skips DISPATCH, so the branches that normally set
``plan_result`` never ran. These tests pin the contract that approve leaves a
terminal ``PlanResult`` and the unified follow-on handoff on scratch so
finalize proceeds and the daemon enqueues the exec goal.
"""

from __future__ import annotations

import types

from soothe.sloop.plans.plan_mode_review import handle_plan_mode_review_answer
from soothe.sloop.relay.relay import LoopRelay


def _build_ctx(
    plan_path: str = "/ws/.soothe/plans/p.md", plan_markdown: str = "# Plan\n\nDo it."
) -> types.SimpleNamespace:
    scratch = types.SimpleNamespace(
        plan_draft_path=plan_path,
        plan_draft_markdown=plan_markdown,
        plan_review_comments=None,
        follow_on=None,
        plan_result=None,
        plan_rejected=False,
        decompose_proposals=[],
        decision=None,
    )
    loop_state = types.SimpleNamespace(
        goal="count one to five",
        thread_id="t1",
        iteration=0,
        workspace="/ws",
    )
    ctx = types.SimpleNamespace(scratch=scratch, loop_state=loop_state, ce=None)

    async def _emit(name, payload):
        pass

    ctx.relay = LoopRelay(loop_id="test", emit=_emit)
    return ctx


def _approve_answer_state() -> dict:
    return {
        "source": "human",
        "answers": ["Approve", ""],
        "defer": False,
        "audit": {},
    }


def _reject_answer_state() -> dict:
    return {
        "source": "human",
        "answers": ["Reject", ""],
        "defer": False,
        "audit": {},
    }


def _state(answer_state: dict, *, scratch: dict | None = None) -> dict:
    relay_state: dict = {
        "answers": [{"interrupt_id": "", "answer": answer_state}],
        "inbox": [],
        "active_origin": "plan_mode_review",
    }
    if scratch is not None:
        relay_state["scratch"] = scratch
    return {"relay_state": relay_state}


def test_approve_sets_terminal_plan_result_on_scratch() -> None:
    """Bug #4: approve must populate ctx.scratch.plan_result so finalize does not fatal."""
    ctx = _build_ctx()
    state = _state(
        _approve_answer_state(),
        scratch={
            "plan_draft_path": ctx.scratch.plan_draft_path,
            "plan_draft_markdown": ctx.scratch.plan_draft_markdown,
        },
    )
    out = handle_plan_mode_review_answer(ctx, state)

    assert out["plan_approved_follow_on"] is True
    pr = ctx.scratch.plan_result
    assert pr is not None, "approve must set ctx.scratch.plan_result for node_goal_completion"
    assert pr.status == "done"
    assert pr.require_goal_completion is False  # ledger_direct: no synthesis call
    assert (pr.full_output or "").strip()  # plan body carried as the goal answer


def test_approve_stashes_follow_on_handoff() -> None:
    """approve stashes the unified follow-on handoff for the daemon enqueue branch."""
    ctx = _build_ctx()
    out = handle_plan_mode_review_answer(ctx, _state(_approve_answer_state()))

    assert out["plan_approved_follow_on"] is True
    sig = ctx.scratch.follow_on
    assert sig is not None
    assert sig.plan_path == ctx.scratch.plan_draft_path
    assert sig.goal_prompt  # resolved from loop_state.goal
    # Unified contract: plan approve is the auto-confirmed exec producer.
    assert sig.kind == "exec"
    assert sig.confirmation == "auto"
    assert sig.interaction_mode == "agent"
    assert sig.follow_on_id.startswith("fol_")
    # Each approve mints a distinct handoff id (consume-once key for the daemon).
    other_ctx = _build_ctx()
    other_out = handle_plan_mode_review_answer(other_ctx, _state(_approve_answer_state()))
    assert other_out["plan_approved_follow_on"] is True
    assert other_ctx.scratch.follow_on.follow_on_id != sig.follow_on_id


def test_approve_clears_clarification_channels() -> None:
    """approve must clear relay_state so routers route → FINALIZE, not AWAIT_USER."""
    ctx = _build_ctx()
    out = handle_plan_mode_review_answer(ctx, _state(_approve_answer_state()))

    assert out["relay_state"]["answers"] == []
    assert out["relay_state"]["inbox"] == []
    assert out["relay_state"]["scratch"] == {}


def test_reject_terminates_without_follow_on() -> None:
    """Reject finalizes the current goal and does not execute the plan."""
    ctx = _build_ctx()
    out = handle_plan_mode_review_answer(ctx, _state(_reject_answer_state()))

    assert out["plan_rejected_terminal"] is True
    assert out["relay_state"]["answers"] == []
    assert out["relay_state"]["scratch"] == {}
    assert ctx.scratch.follow_on is None


def test_reject_leaves_no_plan_result_to_report() -> None:
    """Reject must not build a terminal PlanResult — there is nothing to summarize."""
    ctx = _build_ctx()
    handle_plan_mode_review_answer(ctx, _state(_reject_answer_state()))

    assert ctx.scratch.plan_rejected is True
    assert ctx.scratch.plan_result is None


def test_reject_records_no_goal_completion_ledger_entry() -> None:
    """Reject writes no ledger message: no plan completion, no goal completion."""
    from unittest.mock import patch

    from soothe.sloop.plans import plan_mode_review

    ctx = _build_ctx()
    with (
        patch.object(plan_mode_review, "_record_plan_action_ledger") as action_ledger,
        patch.object(plan_mode_review, "_record_plan_completion_ledger") as completion_ledger,
    ):
        plan_mode_review.handle_plan_mode_review_answer(ctx, _state(_reject_answer_state()))

    action_ledger.assert_not_called()
    completion_ledger.assert_not_called()


def test_approve_action_record_does_not_shadow_terminal_report() -> None:
    """Action records use a planning phase, leaving the plan body as the report."""
    from unittest.mock import MagicMock

    from soothe.sloop.utils.messages import LoopAIMessage, last_ledger_ai_content

    ctx = _build_ctx()
    ctx.ce = MagicMock()
    out = handle_plan_mode_review_answer(ctx, _state(_approve_answer_state()))
    assert out["plan_approved_follow_on"] is True
    phases = [call.args[1] for call in ctx.ce.ledger.record_message.call_args_list]
    assert phases
    assert all(phase == "plan_review_action" for phase in phases)

    state = types.SimpleNamespace(
        loop_messages=[
            LoopAIMessage(content="# Plan body", phase="goal_completion"),
            LoopAIMessage(content="Plan approved by operator.", phase="plan_review_action"),
        ]
    )
    assert last_ledger_ai_content(state) == "# Plan body"


def test_park_resume_round_trip_keeps_plan_draft_on_fresh_relays() -> None:
    """Regression (loop review C-1): first-park scratch must survive the resume filter.

    The relay used to learn its goal id only via hydration, which never runs
    before the FIRST park (``relay_state`` is None until the park writes it).
    The park therefore projected ``scratch.goal_id=None`` while the answer
    turn hydrates with the real goal id — the goal-boundary filter dropped
    the whole scratch and approve handed the exec goal ``plan_path=None``.
    Production constructs the relay with the goal id from the start
    (``strange_loop._build_relay``); this test reproduces that wiring.
    """
    from soothe.sloop.plans.plan_mode_review import build_plan_mode_review_pending

    async def _emit(name: str, payload: object) -> None:
        pass

    # Park side: fresh relay constructed the production way (goal id known).
    park_ctx = _build_ctx()
    park_ctx.goal_record = types.SimpleNamespace(goal_id="goal-1")
    park_ctx.relay = LoopRelay(loop_id="loop-1", emit=_emit, goal_id="goal-1")
    parked = build_plan_mode_review_pending(park_ctx)
    relay_state = parked["relay_state"]

    assert relay_state["scratch"]["goal_id"] == "goal-1"
    assert relay_state["inbox"][0]["goal_id"] == "goal-1"

    # Resume side: fresh relay + fresh scratch, answer recorded on the channel.
    resume_ctx = _build_ctx(plan_path=None, plan_markdown="")
    resume_ctx.goal_record = types.SimpleNamespace(goal_id="goal-1")
    resume_ctx.relay = LoopRelay(loop_id="loop-1", emit=_emit, goal_id="goal-1")
    state = {
        "relay_state": {
            **relay_state,
            "answers": [{"interrupt_id": "", "answer": _approve_answer_state()}],
        }
    }
    out = handle_plan_mode_review_answer(resume_ctx, state)

    assert out["plan_approved_follow_on"] is True
    assert resume_ctx.scratch.plan_draft_path == "/ws/.soothe/plans/p.md"
    assert resume_ctx.scratch.follow_on is not None
    assert resume_ctx.scratch.follow_on.plan_path == "/ws/.soothe/plans/p.md"
