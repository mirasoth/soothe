"""Tests for the relay channel projection / hydration.

Covers the single reentrancy boundary: ``LoopPhaseScratch`` projection into
the ``relay_state`` graph channel and its inverse hydration on a fresh worker
(Rule 15 — fixes the "scratch is not serialized by LangGraph" fragility).
"""

from __future__ import annotations

from soothe.sloop.clarification.origins import ORIGIN_TOOL_APPROVAL
from soothe.sloop.clarification.protocol import ClarificationRequest, LoopStateView
from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch
from soothe.sloop.relay.channel import (
    ScratchProjection,
    build_relay_state_update,
    hydrate_inbox,
    hydrate_scratch_from_relay_state,
    project_inbox,
    project_scratch,
)
from soothe.sloop.relay.inbox import RelayInbox
from soothe.sloop.relay.ticket import ResumeTicket


def _view() -> LoopStateView:
    return LoopStateView(
        goal_id="g",
        goal_description="",
        user_request="",
        iteration=0,
        intent_classification=None,
        plan_summary=None,
        recent_step_outputs=(),
        workspace_summary=None,
        active_skills=(),
        active_mcp_servers=(),
    )


def _request(iid: str = "iii-1") -> ClarificationRequest:
    return ClarificationRequest(
        questions=("Approve?",),
        origin_node=ORIGIN_TOOL_APPROVAL,
        origin_interrupt_id=iid,
        loop_state=_view(),
    )


class TestScratchProjectionRoundTrip:
    def test_project_then_hydrate_restores_fields(self) -> None:
        scratch = LoopPhaseScratch(
            plan_draft_path="/tmp/plan.md",
            plan_draft_markdown="# Plan body",
            plan_review_comments="make it shorter",
            plan_rejected=False,
        )
        update = build_relay_state_update(
            inbox=RelayInbox(),
            scratch=scratch,
            active_origin="plan_mode_review",
            answers=None,
            audit=[],
        )
        assert update["relay_state"]["scratch"]["plan_draft_path"] == "/tmp/plan.md"
        assert update["relay_state"]["scratch"]["plan_draft_markdown"] == "# Plan body"

        fresh = LoopPhaseScratch()
        hydrate_scratch_from_relay_state(fresh, update["relay_state"])
        assert fresh.plan_draft_path == "/tmp/plan.md"
        assert fresh.plan_draft_markdown == "# Plan body"
        assert fresh.plan_review_comments == "make it shorter"

    def test_hydrate_is_idempotent_does_not_clobber(self) -> None:
        scratch = LoopPhaseScratch(plan_draft_path="/tmp/old.md")
        projection = ScratchProjection(plan_draft_path="/tmp/new.md")
        from soothe.sloop.relay.channel import hydrate_scratch

        hydrate_scratch(scratch, projection)
        assert scratch.plan_draft_path == "/tmp/old.md"

    def test_project_skips_ephemeral_fields(self) -> None:
        scratch = LoopPhaseScratch(iteration_perf_start=123.45, step_results=[1, 2])
        projection = project_scratch(scratch)
        assert not hasattr(projection, "iteration_perf_start")
        assert not hasattr(projection, "step_results")

    def test_plan_rejected_round_trips(self) -> None:
        scratch = LoopPhaseScratch(plan_rejected=True)
        update = build_relay_state_update(
            inbox=RelayInbox(),
            scratch=scratch,
            active_origin=None,
            answers=None,
            audit=[],
        )
        fresh = LoopPhaseScratch()
        hydrate_scratch_from_relay_state(fresh, update["relay_state"])
        assert fresh.plan_rejected is True

    def test_decompose_proposals_round_trip_as_models(self) -> None:
        """DecompositionProposals survive a JSON checkpointer round-trip.

        Regression for loop e7df: proposals were projected as bare Pydantic
        objects, then LangGraph's JSON checkpointer serialized them to dicts.
        On hydration the dicts were assigned verbatim, so RECONCILE's
        ``p.parent_step_id`` attribute access raised
        ``'dict' object has no attribute 'parent_step_id'``.
        """
        from soothe.context.decomposition import (
            DecompositionProposal,
            ProposedSubtask,
        )

        scratch = LoopPhaseScratch(
            decompose_proposals=[
                DecompositionProposal(
                    parent_step_id="ROOT",
                    subtasks=[ProposedSubtask(description="child A")],
                )
            ]
        )
        update = build_relay_state_update(
            inbox=RelayInbox(),
            scratch=scratch,
            active_origin=None,
            answers=None,
            audit=[],
        )
        # The projected scratch sub-dict must be JSON-safe (plain dicts, not
        # Pydantic objects) so LangGraph's checkpointer accepts it.
        projected = update["relay_state"]["scratch"]["decompose_proposals"]
        assert projected == [
            {
                "parent_step_id": "ROOT",
                "subtasks": [
                    {
                        "description": "child A",
                        "full_description": "",
                        "expected_output": "",
                        "execution_hint": "auto",
                        "depends_on_local": None,
                        "in_scope": True,
                        "necessary_for_user_goal": True,
                        "derived_from_step_ids": [],
                        "task_complexity": "simple",
                    }
                ],
                "wave_seq": 0,
            }
        ]

        fresh = LoopPhaseScratch()
        hydrate_scratch_from_relay_state(fresh, update["relay_state"])
        assert len(fresh.decompose_proposals) == 1
        proposal = fresh.decompose_proposals[0]
        # Downstream readers use attribute access, not dict keys.
        assert isinstance(proposal, DecompositionProposal)
        assert proposal.parent_step_id == "ROOT"
        assert proposal.subtasks[0].description == "child A"

    def test_hydrate_drops_malformed_decompose_proposal(self) -> None:
        """A partial-checkpoint dict that fails validation is dropped, not kept."""
        from soothe.sloop.relay.channel import ScratchProjection, hydrate_scratch

        scratch = LoopPhaseScratch()
        projection = ScratchProjection(
            decompose_proposals=[
                {"parent_step_id": "ROOT", "subtasks": []},  # min_length=1 violated
            ]
        )
        hydrate_scratch(scratch, projection)
        assert scratch.decompose_proposals == []


class TestInboxSerializeHydrate:
    def test_round_trip_preserves_entries(self) -> None:
        inbox = RelayInbox()
        inbox.enqueue(
            _request("iii-1"),
            resume_ticket=ResumeTicket(thread_id="t1", step_id="s1"),
            step_id="s1",
        )
        inbox.enqueue(
            _request("iii-2"),
            resume_ticket=ResumeTicket(thread_id="t2", step_id="s2"),
            step_id="s2",
        )
        serialized = project_inbox(inbox)
        assert len(serialized) == 2
        assert serialized[0]["resume_ticket"]["thread_id"] == "t1"

        restored = hydrate_inbox({"inbox": serialized})
        assert len(restored) == 2
        assert restored.head.origin_interrupt_id == "iii-1"
        assert restored.head_ticket.thread_id == "t1"

    def test_hydrate_empty_state_returns_empty_inbox(self) -> None:
        assert len(hydrate_inbox(None)) == 0
        assert len(hydrate_inbox({})) == 0
        assert len(hydrate_inbox({"inbox": "not-a-list"})) == 0

    def test_hydrate_skips_malformed_entries(self) -> None:
        bad = {"inbox": [{"no_request": {}}, {"request": {}, "resume_ticket": {}}]}
        restored = hydrate_inbox(bad)
        assert len(restored) == 0

    def test_hydrate_skips_entry_without_thread_id(self) -> None:
        from soothe.sloop.clarification.protocol import request_to_state

        req = _request("iii-1")
        bad = {"inbox": [{"request": request_to_state(req), "resume_ticket": {"thread_id": None}}]}
        restored = hydrate_inbox(bad)
        assert len(restored) == 0


def _parked_scratch(*, goal_id: str | None) -> dict:
    return build_relay_state_update(
        inbox=RelayInbox(),
        scratch=LoopPhaseScratch(
            plan_draft_path="/tmp/goal-a.md",
            plan_draft_markdown="# Goal A plan",
            plan_review_comments="old feedback",
        ),
        active_origin="plan_mode_review",
        answers=None,
        audit=[],
        goal_id=goal_id,
    )["relay_state"]


class TestScratchGoalBoundary:
    def test_hydrate_skips_scratch_from_another_goal(self) -> None:
        fresh = LoopPhaseScratch()
        hydrate_scratch_from_relay_state(
            fresh, _parked_scratch(goal_id="goal-a"), current_goal_id="goal-b"
        )
        assert fresh.plan_draft_path is None
        assert fresh.plan_draft_markdown is None
        assert fresh.plan_review_comments is None

    def test_hydrate_restores_scratch_for_the_same_goal(self) -> None:
        fresh = LoopPhaseScratch()
        hydrate_scratch_from_relay_state(
            fresh, _parked_scratch(goal_id="goal-a"), current_goal_id="goal-a"
        )
        assert fresh.plan_draft_path == "/tmp/goal-a.md"
        assert fresh.plan_draft_markdown == "# Goal A plan"

    def test_hydrate_skips_untagged_checkpoint_scratch(self) -> None:
        # A projection without a goal tag cannot belong to the new goal.
        fresh = LoopPhaseScratch()
        hydrate_scratch_from_relay_state(
            fresh, _parked_scratch(goal_id=None), current_goal_id="goal-b"
        )
        assert fresh.plan_draft_markdown is None


def test_relay_does_not_hydrate_previous_goal_scratch() -> None:
    from soothe.sloop.relay.relay import LoopRelay

    async def _emit(*_args: object, **_kwargs: object) -> None:
        return None

    relay = LoopRelay(loop_id="loop-1", emit=_emit)
    relay.hydrate_from_channels({"scratch": {}}, current_goal_id="goal-a")
    parked = relay.project_to_channels(
        scratch=LoopPhaseScratch(plan_draft_markdown="# Goal A plan")
    )
    assert parked["relay_state"]["scratch"]["goal_id"] == "goal-a"

    fresh = LoopPhaseScratch()
    relay.hydrate_from_channels(parked["relay_state"], scratch=fresh, current_goal_id="goal-b")
    assert fresh.plan_draft_markdown is None


def _threadless_plan_review_state(goal_id: str = "goal-a") -> dict:
    from soothe.sloop.clarification.protocol import request_to_state
    from soothe.sloop.relay.ticket import ResumeTicket, ticket_to_state

    return {
        "inbox": [
            {
                "request": request_to_state(_request("iii-plan")),
                "resume_ticket": ticket_to_state(ResumeTicket()),
                "goal_id": goal_id,
            }
        ]
    }


class TestThreadlessTicketHydration:
    def test_complete_threadless_ticket_survives_hydration(self) -> None:
        """A loop-level park has no CoreAgent fork but is still a valid head."""
        restored = hydrate_inbox(_threadless_plan_review_state(), current_goal_id="goal-a")
        assert len(restored) == 1
        assert restored.head.origin_interrupt_id == "iii-plan"
        assert restored.head_ticket.thread_id is None

    def test_pending_review_is_dropped_for_another_goal(self) -> None:
        restored = hydrate_inbox(_threadless_plan_review_state(), current_goal_id="goal-b")
        assert len(restored) == 0
