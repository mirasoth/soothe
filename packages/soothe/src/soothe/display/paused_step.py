"""Shared contract for the step paused phase (clarification park display).

Three display-side entrances cooperate on the same phase: the live card
binder (this event flips the step card to `paused`), the daemon card ingest
whitelist (the event must reach the binder), and `step_card_reconcile`
(restart replay derives the same phase from the CE DAG). They all read the
constants and the predicate from here so a fourth entrance cannot drift.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from soothe_nano.core.events import LOOP_CLARIFICATION_REQUESTED

# The only wire event that marks a step paused; planner/plan-review origins
# carry no `step_id` and render on their own cards.
STEP_PAUSE_EVENT_TYPE = LOOP_CLARIFICATION_REQUESTED

PAUSED_STEP_PHASE = "paused"
PAUSED_STEP_SUMMARY = "Paused - awaiting clarification"


def paused_step_id_from_event(event_type: str, data: Mapping[str, Any]) -> str | None:
    """Step id this display event marks paused; None for non-step origins."""
    if event_type != STEP_PAUSE_EVENT_TYPE:
        return None
    step_id = str(data.get("step_id") or "").strip()
    return step_id or None


__all__ = [
    "PAUSED_STEP_PHASE",
    "PAUSED_STEP_SUMMARY",
    "STEP_PAUSE_EVENT_TYPE",
    "paused_step_id_from_event",
]
