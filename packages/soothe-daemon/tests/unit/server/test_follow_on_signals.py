"""Unit tests for the follow-on handoff control signals.

The loop worker's control-plane branch (`follow_on_park` / `follow_on_confirm`
/ `follow_on_dismiss`) never starts a model turn: park records the handoff,
confirm validates and enqueues the continuation goal, dismiss drops it.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

from soothe_daemon.server.handlers import DaemonHandlersMixin

_HANDOFF = {
    "follow_on_id": "fol_abc123",
    "kind": "exec",
    "goal_prompt": "do the thing",
    "plan_path": None,
    "interaction_mode": "agent",
    "confirmation": "user",
}


class _StubDaemonHandlers:
    """Minimal stand-in exposing the mixin's follow-on signal handler."""

    def __init__(self) -> None:
        self._pending_follow_ons: dict[str, dict[str, Any]] = {}
        self._loop_input_dispatcher = AsyncMock()
        self._loop_input_dispatcher.enqueue = AsyncMock()

    _handle_follow_on_signal = DaemonHandlersMixin._handle_follow_on_signal


def _stub() -> _StubDaemonHandlers:
    return _StubDaemonHandlers()


async def test_park_records_valid_handoff() -> None:
    h = _stub()
    await h._handle_follow_on_signal("loop-1", "follow_on_park", {"follow_on": dict(_HANDOFF)})
    assert h._pending_follow_ons["loop-1"] == _HANDOFF
    h._loop_input_dispatcher.enqueue.assert_not_called()


async def test_park_ignores_malformed_handoff() -> None:
    h = _stub()
    await h._handle_follow_on_signal("loop-1", "follow_on_park", {"follow_on": {}})
    await h._handle_follow_on_signal("loop-1", "follow_on_park", {})
    await h._handle_follow_on_signal(
        "loop-1", "follow_on_park", {"follow_on": {"follow_on_id": "fol_x"}}
    )
    assert h._pending_follow_ons == {}
    h._loop_input_dispatcher.enqueue.assert_not_called()


async def test_confirm_enqueues_agent_continuation_and_consumes() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal(
        "loop-1",
        "follow_on_confirm",
        {"follow_on_id": "fol_abc123", "as_mode": "agent", "client_id": "c1"},
    )
    h._loop_input_dispatcher.enqueue.assert_awaited_once()
    loop_id, payload = h._loop_input_dispatcher.enqueue.await_args.args
    assert loop_id == "loop-1"
    assert payload["type"] == "input"
    assert payload["text"] == "do the thing"
    assert payload["interaction_mode"] is None
    assert payload["_follow_on_id"] == "fol_abc123"
    assert payload["_auto_enqueued_exec"] is True
    assert "loop-1" not in h._pending_follow_ons


async def test_confirm_as_plan_sets_plan_interaction_mode() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal(
        "loop-1",
        "follow_on_confirm",
        {"follow_on_id": "fol_abc123", "as_mode": "plan"},
    )
    _, payload = h._loop_input_dispatcher.enqueue.await_args.args
    assert payload["interaction_mode"] == "plan"


async def test_confirm_without_parked_handoff_is_rejected() -> None:
    h = _stub()
    await h._handle_follow_on_signal("loop-1", "follow_on_confirm", {"follow_on_id": "fol_abc123"})
    h._loop_input_dispatcher.enqueue.assert_not_called()


async def test_confirm_with_id_mismatch_is_rejected() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal("loop-1", "follow_on_confirm", {"follow_on_id": "fol_other"})
    h._loop_input_dispatcher.enqueue.assert_not_called()
    assert h._pending_follow_ons["loop-1"] == _HANDOFF


async def test_dismiss_drops_matching_handoff() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal("loop-1", "follow_on_dismiss", {"follow_on_id": "fol_abc123"})
    assert "loop-1" not in h._pending_follow_ons
    h._loop_input_dispatcher.enqueue.assert_not_called()


async def test_dismiss_without_parked_handoff_is_noop() -> None:
    h = _stub()
    await h._handle_follow_on_signal("loop-1", "follow_on_dismiss", {"follow_on_id": "fol_abc123"})
    h._loop_input_dispatcher.enqueue.assert_not_called()
