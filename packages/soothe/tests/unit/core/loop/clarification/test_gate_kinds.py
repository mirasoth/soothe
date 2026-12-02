"""IG-SLP-017: one gate classifier for every clarification path."""

from __future__ import annotations

from typing import Any

import pytest

from soothe.sloop.clarification.auto import (
    DEFAULT_CONFIRM_TIMEOUT_S,
    DEFAULT_MIN_CONFIDENCE,
    AutoClarificationPolicy,
)
from soothe.sloop.clarification.gate_kinds import (
    HUMAN_GATE_ORIGINS,
    auto_answer_from_metadata,
    build_requested_payload,
    classify_gate,
    classify_veritas_result,
    human_attached_to,
    tool_approval_proposal_labels,
)
from soothe.sloop.clarification.interactive import InteractiveClarificationPolicy
from soothe.sloop.clarification.origins import (
    ORIGIN_COVERAGE_GATE,
    ORIGIN_EXECUTE,
    ORIGIN_PLAN_MODE_REVIEW,
    ORIGIN_RAIL_PAUSE,
    ORIGIN_TOOL_APPROVAL,
)
from soothe.sloop.clarification.protocol import ClarificationRequest, LoopStateView
from soothe.subagents.veritas.schemas import VeritasAnswerSchema


def _request(origin: str, metadata: dict[str, Any] | None = None) -> ClarificationRequest:
    return ClarificationRequest(
        questions=("Q?",),
        origin_node=origin,  # type: ignore[arg-type]
        origin_interrupt_id="i1",
        loop_state=LoopStateView(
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
        ),
        metadata=metadata or {},
    )


@pytest.mark.parametrize(
    ("origin", "human", "expected"),
    [
        (ORIGIN_TOOL_APPROVAL, True, "auto_confirm"),
        (ORIGIN_TOOL_APPROVAL, False, "human"),  # nobody can confirm a grant
        (ORIGIN_PLAN_MODE_REVIEW, True, "human"),
        (ORIGIN_RAIL_PAUSE, True, "human"),
        (ORIGIN_COVERAGE_GATE, True, "human"),
        (ORIGIN_COVERAGE_GATE, False, "human"),
        (ORIGIN_EXECUTE, True, "auto_confirm"),
        (ORIGIN_EXECUTE, False, "auto"),
    ],
)
def test_classify_gate_truth_table(origin: str, human: bool, expected: str) -> None:
    assert classify_gate(origin, human_attached=human) == expected


def test_human_gate_origins_is_the_closed_structural_set() -> None:
    assert HUMAN_GATE_ORIGINS == {
        ORIGIN_PLAN_MODE_REVIEW,
        ORIGIN_RAIL_PAUSE,
        ORIGIN_COVERAGE_GATE,
    }


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        (("approve",), ("Approve",)),
        (("deny",), ("Reject",)),
        (("Approve & remember",), ("Approve & remember",)),
        (("approve", "reject"), ("Approve", "Reject")),  # one token per tool
        (("maybe",), None),  # outside the decision vocabulary
        (("approve", "maybe"), None),  # one bad token spoils the batch
    ],
)
def test_tool_approval_proposal_labels(answers: tuple[str, ...], expected: Any) -> None:
    option = {
        "options": [{"label": "Approve"}, {"label": "Reject"}, {"label": "Approve & remember"}]
    }
    questions = [option, dict(option)] if len(answers) == 2 else [option]
    assert tool_approval_proposal_labels(questions, answers) == expected


def test_tool_approval_proposal_requires_labelled_options() -> None:
    assert tool_approval_proposal_labels(["Approve run_command?"], ("approve",)) is None


@pytest.mark.parametrize(
    ("confidence", "defer", "rationale", "expected"),
    [
        (0.9, False, "", None),
        (0.65, False, "", None),
        (0.64, False, "", "low_confidence"),
        (0.9, True, "structured_output_failed: x", "structured_output_failed"),
        (0.9, True, "answer_was_question", "answer_was_question"),
        (0.9, True, "needs a human", "explicit"),
    ],
)
def test_classify_veritas_result(
    confidence: float, defer: bool, rationale: str, expected: str | None
) -> None:
    result = VeritasAnswerSchema(
        answers=["a"], confidence=confidence, defer=defer, rationale=rationale
    )
    assert classify_veritas_result(result, min_confidence=DEFAULT_MIN_CONFIDENCE) == expected


def test_defaults_are_shared_by_every_construction_path() -> None:
    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        return VeritasAnswerSchema(answers=["a"], confidence=1.0)

    policy = AutoClarificationPolicy(_veritas)
    assert DEFAULT_MIN_CONFIDENCE == 0.65
    assert policy.min_confidence == DEFAULT_MIN_CONFIDENCE
    assert DEFAULT_CONFIRM_TIMEOUT_S == 10.0
    assert policy.confirm_timeout_s == DEFAULT_CONFIRM_TIMEOUT_S


def test_human_attached_to_follows_the_autopilot_capability() -> None:
    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        return VeritasAnswerSchema(answers=["a"], confidence=1.0)

    assert human_attached_to(None) is False
    assert human_attached_to(InteractiveClarificationPolicy()) is True
    assert human_attached_to(AutoClarificationPolicy(_veritas)) is False
    assert (
        human_attached_to(
            AutoClarificationPolicy(_veritas, interactive_fallback=InteractiveClarificationPolicy())
        )
        is True
    )


@pytest.mark.parametrize(
    "origin", [ORIGIN_TOOL_APPROVAL, ORIGIN_PLAN_MODE_REVIEW, ORIGIN_COVERAGE_GATE]
)
def test_human_gates_announce_manual_without_a_proposal(origin: str) -> None:
    policy = AutoClarificationPolicy(None, interactive_fallback=InteractiveClarificationPolicy())  # type: ignore[arg-type]
    payload = build_requested_payload(policy, _request(origin), step_id="s1")
    assert payload["mode"] == "manual"
    assert payload["step_id"] == "s1"
    assert "auto_answer" not in payload


def test_unanswered_auto_request_announces_manual_until_veritas_rules() -> None:
    policy = AutoClarificationPolicy(None, interactive_fallback=InteractiveClarificationPolicy())  # type: ignore[arg-type]
    payload = build_requested_payload(policy, _request(ORIGIN_EXECUTE))
    assert payload["mode"] == "manual"


def test_known_proposal_announces_auto_confirm() -> None:
    policy = AutoClarificationPolicy(None, interactive_fallback=InteractiveClarificationPolicy())  # type: ignore[arg-type]
    request = _request(ORIGIN_EXECUTE, {"auto_answer": ["yes"], "auto_confidence": 0.8})
    payload = build_requested_payload(policy, request)
    assert payload["mode"] == "auto_confirm"
    assert payload["auto_answer"] == ["yes"]
    assert payload["confidence"] == pytest.approx(0.8)
    assert payload["confirm_timeout_s"] == 10.0


def test_proposal_without_a_window_announces_auto() -> None:
    policy = AutoClarificationPolicy(
        None,  # type: ignore[arg-type]
        interactive_fallback=InteractiveClarificationPolicy(),
        confirm_timeout_s=0,
    )
    request = _request(ORIGIN_EXECUTE, {"auto_answer": ["yes"]})
    assert build_requested_payload(policy, request)["mode"] == "auto"


def test_autopilot_announces_auto_even_with_a_proposal() -> None:
    async def _veritas(_req: ClarificationRequest) -> VeritasAnswerSchema:
        return VeritasAnswerSchema(answers=["a"], confidence=1.0)

    request = _request(ORIGIN_EXECUTE, {"auto_answer": ["yes"]})
    payload = build_requested_payload(AutoClarificationPolicy(_veritas), request)
    assert payload["mode"] == "auto"
    assert "auto_answer" not in payload


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"auto_answer": []},
        {"auto_answer": ["  "]},
        {"auto_answer": "yes"},
    ],
)
def test_malformed_proposals_are_ignored(metadata: Any) -> None:
    assert auto_answer_from_metadata(metadata) is None


def test_origin_only_payload_uses_the_same_rule() -> None:
    policy = AutoClarificationPolicy(None, interactive_fallback=InteractiveClarificationPolicy())  # type: ignore[arg-type]
    assert build_requested_payload(policy, origin_node=ORIGIN_COVERAGE_GATE)["mode"] == "manual"
    assert build_requested_payload(policy, origin_node=ORIGIN_EXECUTE)["mode"] == "manual"
