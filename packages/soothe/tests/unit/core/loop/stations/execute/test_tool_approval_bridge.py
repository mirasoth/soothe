"""Tests for the tool-approval ↔ clarification bridge.

Covers: AutoClarificationPolicy routing for tool_approval (hardcoded human
gate,), answer_to_decision mapping, and the resume-payload
translator in node_execute that converts a relay answer into the HITL
decisions shape.
"""

from __future__ import annotations

import pytest

from soothe.sloop.clarification.origins import (
    ORIGIN_EXECUTE,
    ORIGIN_TOOL_APPROVAL,
)
from soothe.sloop.clarification.protocol import answer_from_state, request_from_state
from soothe.sloop.relay.outbox import (
    build_clarification_resume_payload,
    build_tool_approval_resume_payload,
)

# ---------------------------------------------------------------------------
# tool_approval routing is hardcoded (IG-LOOP-015: force_manual_origins removed)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# answer_to_decision mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer,expected",
    [
        # Canonical decision-card tokens (exact match, case-insensitive).
        ("approve", "approve"),
        ("yes", "approve"),
        ("ok", "approve"),
        ("Allow", "approve"),
        ("proceed", "approve"),
        # IG-LOOP-018: remember tokens map to the plain approve decision —
        # the grant generalization is minted by the executor.
        ("Approve & remember", "approve"),
        ("approve_remember", "approve"),
        ("always", "approve"),
        ("reject", "reject"),
        ("no", "reject"),
        ("deny", "reject"),
        ("cancel", "reject"),
        ("edit", "edit"),
        ("modify", "edit"),
        ("change", "edit"),
        # Unknown or empty answers fail SAFE (review f994682f: a malformed
        # answer must never approve a gated tool call).
        ("", "reject"),
        ("unknown token", "reject"),
        # Prose never resolves a decision — keyword classification removed.
        # "I do not approve" contains an approve token and no exact reject
        # token, so the old substring matcher granted it; exact matching
        # keeps it a reject.
        ("I do not approve", "reject"),
        ("yes, approve the run_command tool call", "reject"),
        ("no, reject — too risky", "reject"),
        ("edit the file_path argument", "reject"),
    ],
)
def test_answer_to_decision_mapping(answer: str, expected: str) -> None:
    from soothe.sloop.relay.outbox import answer_to_decision

    assert answer_to_decision(answer) == expected


# ---------------------------------------------------------------------------
# Resume-payload translator (end-to-end shape)
# ---------------------------------------------------------------------------


def test_tool_approval_resume_payload_from_approve_answer() -> None:
    """A relay 'approve' answer produces the HITL decisions shape."""
    from soothe.sloop.relay.outbox import answer_to_decision

    decision_type = answer_to_decision("approve")
    payload = build_tool_approval_resume_payload("iTA", decisions=[{"type": decision_type}])
    assert payload == {"iTA": {"decisions": [{"type": "approve"}]}}


def test_tool_approval_resume_payload_from_reject_answer() -> None:
    from soothe.sloop.relay.outbox import answer_to_decision

    decision_type = answer_to_decision("no")
    payload = build_tool_approval_resume_payload("iTA", decisions=[{"type": decision_type}])
    assert payload == {"iTA": {"decisions": [{"type": "reject"}]}}


def test_tool_approval_resume_payload_from_edit_answer() -> None:
    from soothe.sloop.relay.outbox import answer_to_decision

    decision_type = answer_to_decision("edit")
    payload = build_tool_approval_resume_payload("iTA", decisions=[{"type": decision_type}])
    assert payload == {"iTA": {"decisions": [{"type": "edit"}]}}


def _bridge_request(origin_node: str) -> object:
    return request_from_state(
        {
            "questions": ["q"],
            "origin_node": origin_node,
            "origin_interrupt_id": "i1",
            "loop_state": {
                "goal_id": "g",
                "goal_description": "",
                "user_request": "",
                "iteration": 0,
                "intent_classification": None,
                "plan_summary": None,
                "recent_step_outputs": [],
                "workspace_summary": None,
                "active_skills": [],
                "active_mcp_servers": [],
            },
        }
    )


def _bridge_answer(answers: tuple[str, ...]) -> object:
    return answer_from_state(
        {
            "answers": list(answers),
            "source": "human",
            "confidence": None,
            "defer": False,
            "audit": {},
        }
    )


def test_build_clarification_resume_payload_tool_approval() -> None:
    """Unified translator emits the HITL decisions shape for tool_approval."""
    req = _bridge_request(ORIGIN_TOOL_APPROVAL)
    ans = _bridge_answer(("approve",))
    payload = build_clarification_resume_payload(req, ans)  # type: ignore[arg-type]
    assert payload == {"i1": {"decisions": [{"type": "approve"}]}}


def test_build_clarification_resume_payload_tool_approval_remember() -> None:
    """IG-LOOP-018: a remember token decodes to the approve decision and
    carries the `remember` audit marker (the HITL middleware reads `type`
    only — grant generalization happens executor-side)."""
    req = _bridge_request(ORIGIN_TOOL_APPROVAL)
    ans = _bridge_answer(("Approve & remember",))
    payload = build_clarification_resume_payload(req, ans)  # type: ignore[arg-type]
    assert payload == {"i1": {"decisions": [{"type": "approve", "remember": True}]}}


def test_build_clarification_resume_payload_tool_approval_multi_action() -> None:
    """Multi-action tool_approval produces one decision per pending tool call.

    Regression test for the bug where ``build_clarification_resume_payload``
    only emitted a single decision regardless of how many action requests
    (hanging tool calls) were pending. The ``HumanInTheLoopMiddleware``
    requires the decisions list length to match the number of hanging tool
    calls — a mismatch raises ``ValueError`` at resume time.
    """
    req = request_from_state(
        {
            "questions": ["q1", "q2"],
            "origin_node": ORIGIN_TOOL_APPROVAL,
            "origin_interrupt_id": "i2",
            "loop_state": {
                "goal_id": "g",
                "goal_description": "",
                "user_request": "",
                "iteration": 0,
                "intent_classification": None,
                "plan_summary": None,
                "recent_step_outputs": [],
                "workspace_summary": None,
                "active_skills": [],
                "active_mcp_servers": [],
            },
            "metadata": {
                "action_requests": [
                    {"name": "run_command", "args": {"command": "git log"}},
                    {"name": "run_command", "args": {"command": "git diff"}},
                ],
            },
        }
    )
    ans = _bridge_answer(("approve", "approve"))
    payload = build_clarification_resume_payload(req, ans)  # type: ignore[arg-type]
    assert payload == {"i2": {"decisions": [{"type": "approve"}, {"type": "approve"}]}}


def test_build_clarification_resume_payload_tool_approval_multi_answer_no_metadata() -> None:
    """When action_requests metadata is missing, fall back to answer count."""
    req = _bridge_request(ORIGIN_TOOL_APPROVAL)
    ans = _bridge_answer(("approve", "reject"))
    payload = build_clarification_resume_payload(req, ans)  # type: ignore[arg-type]
    assert payload == {"i1": {"decisions": [{"type": "approve"}, {"type": "reject"}]}}


def test_build_clarification_resume_payload_ask_user() -> None:
    """Unified translator delivers answers verbatim for ask_user (execute)."""
    req = _bridge_request(ORIGIN_EXECUTE)
    ans = _bridge_answer(("run the tests",))
    payload = build_clarification_resume_payload(req, ans)  # type: ignore[arg-type]
    assert payload == {"i1": {"answers": ["run the tests"]}}


def test_build_clarification_resume_payload_instructive_reject() -> None:
    """Instructive reject attaches the safety reason as ``message`` on the
    reject decision so the model's ToolMessage explains why the call was blocked."""
    req = _bridge_request(ORIGIN_TOOL_APPROVAL)
    ans = answer_from_state(
        {
            "answers": ["reject"],
            "source": "static",
            "confidence": 1.0,
            "defer": False,
            "audit": {
                "stage": "safety_check",
                "reason": "Command blocked by security rule: rm\\s+-rf\\b",
                "rule_id": "command.dangerous.rm_rf",
                "instructive": True,
            },
        }
    )
    payload = build_clarification_resume_payload(req, ans)  # type: ignore[arg-type]
    decisions = payload["i1"]["decisions"]
    assert len(decisions) == 1
    assert decisions[0]["type"] == "reject"
    assert decisions[0]["message"] == "Command blocked by security rule: rm\\s+-rf\\b"


def test_build_clarification_resume_payload_non_instructive_reject_no_message() -> None:
    """A plain human reject (no instructive audit) has no ``message`` field."""
    req = _bridge_request(ORIGIN_TOOL_APPROVAL)
    ans = _bridge_answer(("reject",))  # default audit={}
    payload = build_clarification_resume_payload(req, ans)  # type: ignore[arg-type]
    decisions = payload["i1"]["decisions"]
    assert len(decisions) == 1
    assert decisions[0]["type"] == "reject"
    assert "message" not in decisions[0]


# ---------------------------------------------------------------------------
# AutoClarificationPolicy routing: tool_approval is a hardcoded human gate
# ---------------------------------------------------------------------------


def test_auto_policy_routes_tool_approval_to_human() -> None:
    """tool_approval without a human is a human gate (gate_kinds owns the set);
    with a human it is an auto_confirm proposal the human must confirm."""
    from soothe.sloop.clarification.gate_kinds import HUMAN_GATE_ORIGINS, classify_gate

    assert ORIGIN_TOOL_APPROVAL not in HUMAN_GATE_ORIGINS
    assert classify_gate(ORIGIN_TOOL_APPROVAL, human_attached=True) == "auto_confirm"
    assert classify_gate(ORIGIN_TOOL_APPROVAL, human_attached=False) == "human"
    assert "plan_mode_review" in HUMAN_GATE_ORIGINS
    assert "rail_pause" in HUMAN_GATE_ORIGINS
    assert "coverage_gate" in HUMAN_GATE_ORIGINS
    assert "execute" not in HUMAN_GATE_ORIGINS
