"""Tests for the approved-plan sections in execute-step envelopes (IG-SLP-016).

After DISPATCH grounds the approved plan body onto the root step description,
sub-step envelopes carry a compact path-only APPROVED PLAN reference so
executors can recover plan details their description omitted. A body present
on state keeps the full section.
"""

from __future__ import annotations

from soothe.prompts.user_message import UserMessageBuilder
from soothe.sloop.plans.grounding import APPROVED_PLAN_REFERENCE_HINT


def test_full_body_renders_full_section() -> None:
    msg = UserMessageBuilder().build_execute_step_message(
        "Do the work",
        approved_plan_path="/ws/.soothe/plans/plan.md",
        approved_plan_markdown="## Plan: X\n\nBody.",
    )
    assert "APPROVED PLAN:" in msg
    assert "path: /ws/.soothe/plans/plan.md" in msg
    assert "## Plan: X" in msg


def test_path_only_renders_reference_section() -> None:
    msg = UserMessageBuilder().build_execute_step_message(
        "Implement the worker video branch",
        approved_plan_path="/ws/.soothe/plans/plan.md",
        approved_plan_markdown=None,
    )
    assert "APPROVED PLAN:" in msg
    assert "path: /ws/.soothe/plans/plan.md" in msg
    assert APPROVED_PLAN_REFERENCE_HINT in msg
    # The full body must NOT be injected.
    assert "## Plan: X" not in msg


def test_no_plan_no_section() -> None:
    msg = UserMessageBuilder().build_execute_step_message(
        "Do the work",
        approved_plan_path=None,
        approved_plan_markdown=None,
    )
    assert "APPROVED PLAN:" not in msg


def test_blank_body_with_path_falls_back_to_reference() -> None:
    msg = UserMessageBuilder().build_execute_step_message(
        "Do the work",
        approved_plan_path="/ws/.soothe/plans/plan.md",
        approved_plan_markdown="   ",
    )
    assert "path: /ws/.soothe/plans/plan.md" in msg
    assert APPROVED_PLAN_REFERENCE_HINT in msg
