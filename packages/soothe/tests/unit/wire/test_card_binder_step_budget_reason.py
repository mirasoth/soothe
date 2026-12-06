"""Wire binding of the tool-budget-exhausted reason into STEP_PROGRESS cards."""

from __future__ import annotations

from soothe.display.card_binder import (
    convert_event_to_message_data,
    merge_step_progress,
)
from soothe.display.transcript_types import MessageType


def _event_row(event_type: str, payload: dict[str, object]) -> dict[str, object]:
    """Persisted activity-event row (kind=event) with the typed payload."""
    return {
        "kind": "event",
        "timestamp": "2026-01-01T00:00:00Z",
        "data": {"type": event_type, **payload},
    }


_BUDGET_COMPLETED_EVENT = _event_row(
    "soothe.cognition.strange_loop.step.completed",
    {
        "step_id": "s1",
        "description": "lookup sweep",
        "success": True,
        "summary": "Done [75 tools]",
        "duration_ms": 40_000,
        "tool_call_count": 75,
        "reason": "tool_budget_exhausted",
    },
)

_PLAIN_COMPLETED_EVENT = _event_row(
    "soothe.cognition.strange_loop.step.completed",
    {
        "step_id": "s2",
        "description": "plain step",
        "success": True,
        "summary": "Done [2 tools]",
        "duration_ms": 4_000,
        "tool_call_count": 2,
    },
)

_STARTED_EVENT = _event_row(
    "soothe.cognition.strange_loop.step.started",
    {"step_id": "s1", "description": "lookup sweep"},
)


def test_budget_completion_binds_reason_to_step_card() -> None:
    card = convert_event_to_message_data(_BUDGET_COMPLETED_EVENT)
    assert card is not None
    assert card.type == MessageType.STEP_PROGRESS
    assert card.step_progress_phase == "success"
    assert card.step_reason == "tool_budget_exhausted"


def test_plain_completion_leaves_reason_none() -> None:
    card = convert_event_to_message_data(_PLAIN_COMPLETED_EVENT)
    assert card is not None
    assert card.step_reason is None


def test_merge_preserves_reason_from_completion_event() -> None:
    started = convert_event_to_message_data(_STARTED_EVENT)
    completed = convert_event_to_message_data(_BUDGET_COMPLETED_EVENT)
    merged = merge_step_progress(started, completed)
    assert merged.step_reason == "tool_budget_exhausted"


def test_merge_keeps_reason_when_later_event_lacks_it() -> None:
    started = convert_event_to_message_data(_STARTED_EVENT)
    completed = convert_event_to_message_data(_BUDGET_COMPLETED_EVENT)
    merged = merge_step_progress(started, completed)
    # A later event without a reason must not erase the recorded one.
    plain_later = convert_event_to_message_data(_PLAIN_COMPLETED_EVENT)
    merged_again = merge_step_progress(merged, plain_later)
    assert merged_again.step_reason == "tool_budget_exhausted"
