"""Status vocabulary bridge across CE, checkpoint goal index, and loop checkpoint."""

from __future__ import annotations

from typing import Literal

LoopCheckpointStatus = Literal["idle", "running", "interrupted"]

_GOAL_INDEX_IN_FLIGHT: frozenset[str] = frozenset({"running", "interrupted"})

_CE_TO_INDEX_STATUS: dict[str, str] = {
    "pending": "running",
    "active": "running",
    "awaiting_clarification": "awaiting_clarification",
    "completed": "completed",
    "failed": "failed",
    "suspended": "interrupted",
    "blocked": "interrupted",
    "cancelled": "cancelled",
    "validated": "completed",
}


def is_goal_index_in_flight(status: str) -> bool:
    """Return True when a checkpoint goal index entry is still in flight."""
    return status in _GOAL_INDEX_IN_FLIGHT


def map_ce_to_index_status(ce_status: str) -> str:
    """Map a CE ``GoalNode.status`` to the checkpoint ``GoalIndexEntry.status``.

    CE is the sole source of truth for goal lifecycle status (RFC-SDK-003 §6).
    The checkpoint index status is a derived read-through cache.
    """
    return _CE_TO_INDEX_STATUS.get(ce_status, "running")


def suggest_loop_checkpoint_status(
    *,
    loop_status: str,
    goal_index_statuses: list[str],
) -> LoopCheckpointStatus:
    """Suggest loop-level status from goal-index rows (recovery helper)."""
    if any(is_goal_index_in_flight(s) for s in goal_index_statuses):
        return "running"
    if loop_status in ("idle", "running", "interrupted"):
        return loop_status  # type: ignore[return-value]
    return "idle"
