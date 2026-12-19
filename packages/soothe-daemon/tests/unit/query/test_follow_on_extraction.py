"""Unit tests for the unified follow-on extraction helper.

The engine's follow-on enqueue branch consumes any producing mode through one
code path. These tests pin the current ``follow_on`` wire contract and the
rejection of malformed payloads.
"""

from __future__ import annotations

from typing import Any

from soothe_nano.core.events import (
    LOOP_CLARIFICATION_ANSWERED,
    LOOP_CLARIFICATION_DEFERRED,
    LOOP_CLARIFICATION_REQUESTED,
)

from soothe_daemon.query.engine import _extract_follow_on, _turn_event_signals


def _completed(data: dict[str, Any]) -> dict[str, Any]:
    return {"type": "soothe.internal.strange_loop.completed", **data}


def test_extracts_current_follow_on_contract() -> None:
    data = _completed(
        {
            "follow_on": {
                "follow_on_id": "fol_abc123",
                "kind": "exec",
                "goal_prompt": "do it",
                "plan_path": "/ws/plans/p.md",
                "origin_mode": "plan",
                "confirmation": "auto",
            }
        }
    )
    sig = _extract_follow_on(data)
    assert sig is not None
    assert sig["follow_on_id"] == "fol_abc123"
    assert sig["confirmation"] == "auto"
    assert sig["goal_prompt"] == "do it"


def test_malformed_payloads_return_none() -> None:
    assert _extract_follow_on(None) is None
    assert _extract_follow_on("not-a-dict") is None
    assert _extract_follow_on(_completed({})) is None
    assert _extract_follow_on(_completed({"follow_on": None})) is None
    assert _extract_follow_on(_completed({"follow_on": "flat-string"})) is None
    assert _extract_follow_on(_completed({"follow_on": {}})) is None
    assert _extract_follow_on(_completed({"unrelated": {}})) is None


def test_turn_event_signals_tracks_clarification_park_and_token_max() -> None:
    state = (False, False, 0)
    state = _turn_event_signals(
        {"type": LOOP_CLARIFICATION_REQUESTED},
        clarification_inflight=state[0],
        clarification_park=state[1],
        tokens_seen=state[2],
    )
    assert state == (True, False, 0)
    state = _turn_event_signals(
        {"type": LOOP_CLARIFICATION_DEFERRED, "total_tokens_used": 42},
        clarification_inflight=state[0],
        clarification_park=state[1],
        tokens_seen=state[2],
    )
    assert state == (True, True, 42)
    state = _turn_event_signals(
        {"type": LOOP_CLARIFICATION_ANSWERED, "total_tokens_used": True},
        clarification_inflight=state[0],
        clarification_park=state[1],
        tokens_seen=state[2],
    )
    assert state == (False, True, 42)
