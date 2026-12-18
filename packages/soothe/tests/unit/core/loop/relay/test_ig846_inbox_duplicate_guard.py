"""IG-846: `RelayInbox` per-step/question duplicate suppression.

Loop 7e4b: a re-dispatched step stacked a second ticket (`a904`) for the same
unanswered question behind its own earlier entry (`33cb`), so one question
consumed two answer turns. The guard compares structural fields only — origin,
whitespace-normalized question text, and tool-approval action requests — no
keyword heuristics.
"""

from __future__ import annotations

from soothe.sloop.clarification.origins import ORIGIN_EXECUTE, ORIGIN_TOOL_APPROVAL
from soothe.sloop.clarification.protocol import ClarificationRequest, LoopStateView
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


def _ask(iid: str, questions: tuple[str, ...]) -> ClarificationRequest:
    return ClarificationRequest(
        questions=questions,
        origin_node=ORIGIN_EXECUTE,  # type: ignore[arg-type]
        origin_interrupt_id=iid,
        loop_state=_view(),
    )


def _approval(iid: str, name: str, args: dict[str, object]) -> ClarificationRequest:
    return ClarificationRequest(
        questions=(f"Approve {name}?",),
        origin_node=ORIGIN_TOOL_APPROVAL,  # type: ignore[arg-type]
        origin_interrupt_id=iid,
        loop_state=_view(),
        metadata={"action_requests": [{"name": name, "args": args}]},
    )


def _enqueue(inbox: RelayInbox, request: ClarificationRequest, step_id: str) -> None:
    inbox.enqueue(request, resume_ticket=ResumeTicket(step_id=step_id), step_id=step_id)


class TestRelayInboxDuplicateGuard:
    def test_identical_question_for_same_step_is_suppressed(self) -> None:
        q = RelayInbox()
        _enqueue(q, _ask("i1", ("Which scope?",)), "VKV-04")
        _enqueue(q, _ask("i2", ("Which scope?",)), "VKV-04")
        assert len(q) == 1
        assert q.peek().request.origin_interrupt_id == "i1"

    def test_whitespace_normalization_still_suppresses(self) -> None:
        q = RelayInbox()
        _enqueue(q, _ask("i1", ("Which   scope?",)), "s0")
        _enqueue(q, _ask("i2", (" Which scope? ",)), "s0")
        assert len(q) == 1

    def test_distinct_question_for_same_step_enqueues(self) -> None:
        q = RelayInbox()
        _enqueue(q, _ask("i1", ("Which scope?",)), "s0")
        _enqueue(q, _ask("i2", ("Which region?",)), "s0")
        assert len(q) == 2

    def test_same_question_for_different_step_enqueues(self) -> None:
        q = RelayInbox()
        _enqueue(q, _ask("i1", ("Which scope?",)), "s0")
        _enqueue(q, _ask("i2", ("Which scope?",)), "s1")
        assert len(q) == 2

    def test_approval_same_action_args_suppressed(self) -> None:
        q = RelayInbox()
        _enqueue(q, _approval("i1", "run_command", {"command": "helm upgrade"}), "s0")
        _enqueue(q, _approval("i2", "run_command", {"command": "helm upgrade"}), "s0")
        assert len(q) == 1

    def test_approval_different_args_enqueues(self) -> None:
        q = RelayInbox()
        _enqueue(q, _approval("i1", "run_command", {"command": "helm upgrade"}), "s0")
        _enqueue(q, _approval("i2", "run_command", {"command": "helm rollback"}), "s0")
        assert len(q) == 2

    def test_consumed_duplicate_reask_is_allowed_after_dequeue(self) -> None:
        """Answered entries leave the queue, so a later identical re-ask lands."""
        q = RelayInbox()
        _enqueue(q, _ask("i1", ("Which scope?",)), "s0")
        q.dequeue()
        _enqueue(q, _ask("i2", ("Which scope?",)), "s0")
        assert len(q) == 1
        assert q.peek().request.origin_interrupt_id == "i2"
