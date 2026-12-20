"""Paused step phase: CLI card-wire consumption, store round trip, host parity.

The runtime DAG forbids ``soothe_cli`` → ``soothe``, so the CLI keeps its own
copy of the phase literal in ``display/step_phases.py``; the parity test here is
the client-axis guard against drift.

Test-only cross-axis import: the boundary checker scans ``src/`` only, so a
test importing ``soothe`` does not reverse the runtime dependency arrow.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from soothe_client.core.events import CARD_UPDATED
from soothe_client.display.transcript_types import MessageData, MessageType

from soothe_cli.commands.binding import message_from_widget, message_to_widget
from soothe_cli.display.step_phases import PAUSED_STEP_PHASE
from soothe_cli.tui.app._messages_mixin import _MessagesMixin
from soothe_cli.tui.widgets.context_data import _LIVE_STEP_PHASE_TO_STATUS  # noqa: SLF001
from soothe_cli.tui.widgets.messages import CognitionStepMessage


class _PausedCardHost(_MessagesMixin):
    """Minimal host applying a `soothe.card.updated` patch without a Textual App."""

    def __init__(self, step: CognitionStepMessage) -> None:
        self._message_store = SimpleNamespace(update_message=lambda *_a, **_k: True)
        self._ui_adapter = SimpleNamespace(_current_step_messages={step._step_id: step})  # noqa: SLF001

    def query_one(self, selector: str) -> Any:
        raise LookupError(selector)


def _paused_card() -> MessageData:
    return MessageData(
        type=MessageType.STEP_PROGRESS,
        content="",
        id="stp-paused",
        step_progress_id="S1",
        step_progress_description="Ask the operator",
        step_progress_phase=PAUSED_STEP_PHASE,
        step_summary="Paused - awaiting clarification",
    )


def test_paused_phase_matches_host_contract() -> None:
    from soothe.display.paused_step import PAUSED_STEP_PHASE as HOST_PAUSED_STEP_PHASE

    assert PAUSED_STEP_PHASE == HOST_PAUSED_STEP_PHASE


def test_restored_paused_step_defers_the_awaiting_notice() -> None:
    widget = message_to_widget(_paused_card())

    assert isinstance(widget, CognitionStepMessage)
    assert widget._deferred_awaiting_clarification is True  # noqa: SLF001
    assert widget._deferred_running is False  # noqa: SLF001


def test_paused_step_round_trips_through_the_store() -> None:
    widget = message_to_widget(_paused_card())
    widget._flush_deferred_state_on_mount()  # noqa: SLF001

    restored = message_to_widget(message_from_widget(widget))

    assert isinstance(restored, CognitionStepMessage)
    assert restored._deferred_awaiting_clarification is True  # noqa: SLF001


def test_resumed_step_stops_reporting_the_paused_phase() -> None:
    widget = message_to_widget(_paused_card())
    widget._flush_deferred_state_on_mount()  # noqa: SLF001
    widget.set_running()

    assert message_from_widget(widget).step_progress_phase == "running"


def test_live_step_status_treats_paused_as_pending() -> None:
    assert _LIVE_STEP_PHASE_TO_STATUS[PAUSED_STEP_PHASE] == "pending"


@pytest.mark.asyncio
async def test_card_update_pauses_the_mounted_step() -> None:
    step = CognitionStepMessage("S1", "Ask the operator", id="stp-paused")
    host = _PausedCardHost(step)

    handled = await host._apply_card_wire_frame(
        {
            "type": CARD_UPDATED,
            "card_id": "stp-paused",
            "kind": "step_progress",
            "data": {
                "step_progress_id": "S1",
                "step_progress_phase": PAUSED_STEP_PHASE,
                "step_summary": "Paused - awaiting clarification",
            },
        }
    )

    assert handled is True
    assert step._status == "pending"  # noqa: SLF001
    assert step._awaiting_clarification is True  # noqa: SLF001
