"""IG-846: step-origin clarification requests flip the step card to paused."""

from __future__ import annotations

from soothe.display.card_binder import (
    convert_event_to_message_data,
    merge_step_progress,
)
from soothe.display.transcript_types import MessageData, MessageType


def _event_row(event_type: str, payload: dict[str, object]) -> dict[str, object]:
    return {
        "kind": "event",
        "timestamp": "2026-01-01T00:00:00Z",
        "data": {"type": event_type, **payload},
    }


class TestClarificationRequestedBinding:
    def test_step_origin_event_builds_paused_card(self) -> None:
        card = convert_event_to_message_data(
            _event_row(
                "soothe.loop.clarification.requested",
                {"step_id": "VKV-01", "origin_node": "execute", "mode": "manual"},
            )
        )
        assert card is not None
        assert card.type is MessageType.STEP_PROGRESS
        assert card.step_progress_id == "VKV-01"
        assert card.step_progress_phase == "paused"
        assert card.step_summary == "Paused - awaiting clarification"

    def test_non_step_origin_event_is_dropped(self) -> None:
        card = convert_event_to_message_data(
            _event_row(
                "soothe.loop.clarification.requested",
                {"step_id": "", "origin_node": "plan_review", "mode": "manual"},
            )
        )
        assert card is None

    def test_paused_merges_onto_existing_running_card(self) -> None:
        running = MessageData(
            type=MessageType.STEP_PROGRESS,
            content="",
            timestamp=1.0,
            step_progress_id="VKV-01",
            step_progress_description="Build the overlay",
            step_progress_phase="running",
        )
        paused = convert_event_to_message_data(
            _event_row(
                "soothe.loop.clarification.requested",
                {"step_id": "VKV-01", "origin_node": "execute"},
            )
        )
        assert paused is not None
        merged = merge_step_progress(running, paused)
        assert merged.step_progress_phase == "paused"
        # The started card's description survives the "(step)" placeholder.
        assert merged.step_progress_description == "Build the overlay"
        assert merged.step_progress_id == "VKV-01"

    def test_completion_after_pause_wins_phase(self) -> None:
        paused = convert_event_to_message_data(
            _event_row(
                "soothe.loop.clarification.requested",
                {"step_id": "VKV-01", "origin_node": "execute"},
            )
        )
        assert paused is not None
        completed = convert_event_to_message_data(
            _event_row(
                "soothe.cognition.strange_loop.step.completed",
                {
                    "step_id": "VKV-01",
                    "description": "Build the overlay",
                    "success": True,
                    "summary": "overlay built",
                    "duration_ms": 42_000,
                    "tool_call_count": 3,
                },
            )
        )
        assert completed is not None
        merged = merge_step_progress(paused, completed)
        assert merged.step_progress_phase == "success"
        assert merged.step_progress_id == "VKV-01"
