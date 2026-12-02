"""Tests for clearing a stale offloading spinner on stream progress."""

from __future__ import annotations

import pytest

from soothe_cli.display.spinner_labels import SPINNER_LABEL_RETRYING, SPINNER_LABEL_THINKING
from soothe_cli.runtime.presentation.engine import PresentationEngine
from soothe_cli.runtime.state.session_stats import TurnEventStats
from soothe_cli.runtime.turn.prepare import (
    STEP_DISPATCH_RETRY_EVENT,
    STEP_HEARTBEAT_EVENT,
    TurnPrepareState,
    prepare_turn_chunk,
)
from soothe_cli.tui.textual_adapter import _replace_stale_offloading_spinner


class _FakeAdapter:
    def __init__(self) -> None:
        self._tool_to_step: dict[str, str] = {}
        self._clarification_pending: bool = False
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def _set_spinner(self, status: str, **kwargs: object) -> None:
        self.calls.append((status, kwargs))


@pytest.mark.parametrize("event_type", [STEP_HEARTBEAT_EVENT, STEP_DISPATCH_RETRY_EVENT])
def test_stream_progress_events_reach_applier(event_type: str) -> None:
    state = TurnPrepareState(
        ev_stats=TurnEventStats(),
        presentation=PresentationEngine(),
    )
    prepared = prepare_turn_chunk(
        state,
        ((), "custom", {"type": event_type, "step_id": "GDK-01"}),
    )

    assert prepared is not None
    assert prepared.skip is False


@pytest.mark.asyncio
async def test_heartbeat_replaces_offloading_with_thinking() -> None:
    adapter = _FakeAdapter()

    await _replace_stale_offloading_spinner(
        adapter,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
        event_type=STEP_HEARTBEAT_EVENT,
        data={"type": STEP_HEARTBEAT_EVENT, "step_id": "GDK-01"},
        goal_loop_start_monotonic=1.0,
        turn_start_monotonic=2.0,
    )

    assert adapter.calls == [(SPINNER_LABEL_THINKING, {"turn_start_mono": 1.0})]


@pytest.mark.asyncio
async def test_dispatch_retry_replaces_offloading_with_retry_hint() -> None:
    adapter = _FakeAdapter()

    await _replace_stale_offloading_spinner(
        adapter,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
        event_type=STEP_DISPATCH_RETRY_EVENT,
        data={"type": STEP_DISPATCH_RETRY_EVENT, "attempt": 2, "max_attempts": 6},
        goal_loop_start_monotonic=1.0,
        turn_start_monotonic=2.0,
    )

    assert adapter.calls == [
        (
            SPINNER_LABEL_RETRYING,
            {"turn_start_mono": 1.0, "hint_extra": "attempt 2/6"},
        )
    ]
