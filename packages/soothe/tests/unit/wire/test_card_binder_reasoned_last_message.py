"""Step-completion `reasoned` events bind the last agent message onto the card."""

from __future__ import annotations

from soothe.display.card_binder import convert_event_to_message_data
from soothe.display.transcript_types import MessageType


def _reasoned_event(payload: dict[str, object]) -> dict[str, object]:
    return {
        "kind": "event",
        "timestamp": "2026-01-01T00:00:00Z",
        "data": {
            "type": "soothe.cognition.strange_loop.reasoned",
            **payload,
        },
    }


def test_reasoned_event_binds_last_agent_message() -> None:
    event = _reasoned_event(
        {
            "status": "",
            "iteration": 2,
            "plan_action": "",
            "assessment_reasoning": "",
            "plan_reasoning": "I finished the first step.",
            "last_agent_message": "The grep found 3 matches in binding.py.",
        }
    )
    card = convert_event_to_message_data(event)
    assert card is not None
    assert card.type == MessageType.COGNITION_REASON
    assert card.cognition_plan_strategy == "I finished the first step."
    assert card.cognition_plan_last_message == "The grep found 3 matches in binding.py."


def test_reasoned_event_without_last_message_keeps_none() -> None:
    event = _reasoned_event(
        {
            "status": "",
            "iteration": 1,
            "assessment_reasoning": "Evidence is accumulating.",
        }
    )
    card = convert_event_to_message_data(event)
    assert card is not None
    assert card.cognition_plan_last_message is None


def test_reasoned_event_empty_last_message_normalizes_to_none() -> None:
    event = _reasoned_event(
        {
            "status": "",
            "iteration": 1,
            "plan_reasoning": "Working on it.",
            "last_agent_message": "   ",
        }
    )
    card = convert_event_to_message_data(event)
    assert card is not None
    assert card.cognition_plan_last_message is None
