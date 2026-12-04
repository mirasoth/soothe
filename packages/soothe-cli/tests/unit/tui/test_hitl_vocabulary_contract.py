"""Cross-axis contract: the CLI-side HITL vocabulary mirrors the host.

The dependency DAG forbids ``soothe_cli`` → ``soothe`` in runtime source, so
the CLI keeps its own copy of the wire strings in ``hitl_vocabulary.py``. This
test is the client-axis guard that the copy stays aligned with the host's
canonical ``approval_options`` / ``plan_mode_review`` / ``origins`` modules
(the two axes couple only via the wire protocol, kept honest by contract tests
rather than shared imports).

Test-only cross-axis import: the boundary checker scans ``src/`` only, so a
test importing ``soothe`` does not reverse the runtime dependency arrow.
"""

from __future__ import annotations

import pytest

from soothe_cli.tui.hitl_vocabulary import (
    APPROVE_LABEL,
    APPROVE_REMEMBER_LABEL,
    HITL_ORIGINS,
    ORIGIN_PLAN_MODE_REVIEW,
    ORIGIN_TOOL_APPROVAL,
    PLAN_REVIEW_ACTIONS,
    REFINE_LABEL,
    REJECT_LABEL,
    TOOL_APPROVAL_ACTIONS,
)


@pytest.fixture(scope="module")
def host():  # noqa: ANN201
    """Import the host vocabulary modules once for the whole module."""
    from soothe.sloop.clarification import approval_options, origins
    from soothe.sloop.plans import plan_mode_review

    return approval_options, origins, plan_mode_review


def test_origin_strings_match_host(host) -> None:  # noqa: ANN001
    _, origins, _ = host
    assert ORIGIN_PLAN_MODE_REVIEW == origins.ORIGIN_PLAN_MODE_REVIEW
    assert ORIGIN_TOOL_APPROVAL == origins.ORIGIN_TOOL_APPROVAL
    assert HITL_ORIGINS == frozenset(
        {origins.ORIGIN_PLAN_MODE_REVIEW, origins.ORIGIN_TOOL_APPROVAL}
    )


def test_decision_labels_match_host(host) -> None:  # noqa: ANN001
    approval_options, _, plan_mode_review = host
    assert APPROVE_LABEL == approval_options.APPROVE_LABEL
    assert APPROVE_REMEMBER_LABEL == approval_options.APPROVE_REMEMBER_LABEL
    assert REJECT_LABEL == approval_options.REJECT_LABEL
    # Plan-review "Refine" is the third option in the host's question spec.
    plan_options = plan_mode_review._PLAN_MODE_REVIEW_QUESTIONS[0]["options"]  # noqa: SLF001
    plan_labels = {str(opt["label"]) for opt in plan_options}
    assert REFINE_LABEL in plan_labels
    assert plan_labels == {APPROVE_LABEL, REJECT_LABEL, REFINE_LABEL}


def test_tool_approval_actions_are_exactly_host_decision_options(host) -> None:  # noqa: ANN001
    """The CLI's tool-approval action set has no dead tokens.

    The host ``decision_options()`` offers only Approve / Approve & remember /
    Reject; a CLI-side "Edit" action would be a branch for a producer that
    never exists (Rule 19). This test fails if the two sets diverge.
    """
    approval_options, _, _ = host
    # decision_options only offers "remember" for a generalizable action; the
    # label set is the union of both shapes.
    plain = {str(opt["label"]) for opt in approval_options.decision_options("x", {})}
    assert plain == {APPROVE_LABEL, REJECT_LABEL}
    assert APPROVE_REMEMBER_LABEL in TOOL_APPROVAL_ACTIONS
    assert TOOL_APPROVAL_ACTIONS == frozenset({APPROVE_LABEL, APPROVE_REMEMBER_LABEL, REJECT_LABEL})


def test_plan_review_actions_match_host_question_spec(host) -> None:  # noqa: ANN001
    _, _, plan_mode_review = host
    plan_options = plan_mode_review._PLAN_MODE_REVIEW_QUESTIONS[0]["options"]  # noqa: SLF001
    host_labels = {str(opt["label"]) for opt in plan_options}
    assert PLAN_REVIEW_ACTIONS == host_labels
