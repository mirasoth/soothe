"""Unit tests for the unified follow-on extraction helper.

The engine's follow-on enqueue branch consumes any producing mode through one
code path. These tests pin the current ``follow_on`` wire contract and the
rejection of malformed payloads.
"""

from __future__ import annotations

from typing import Any

from soothe_daemon.query.engine import _extract_follow_on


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
                "interaction_mode": "agent",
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
