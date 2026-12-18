"""Status vocabulary bridge across CE, checkpoint goal index, and loop checkpoint.

Single owner of every lifecycle-status string used in this layer: the
goal-index statuses, the loop-level checkpoint statuses, and the CE→index
mapping. Writers and readers import the constants instead of spelling raw
strings (previously ~20 raw spellings across 10 files — one typo silently
broke a status state machine).
"""

from __future__ import annotations

from typing import Final, Literal

LoopCheckpointStatus = Literal["idle", "running", "interrupted"]

# --- Goal-index + checkpoint lifecycle statuses (single source) ---

STATUS_IDLE: Final = "idle"
STATUS_RUNNING: Final = "running"
STATUS_COMPLETED: Final = "completed"
STATUS_FAILED: Final = "failed"
STATUS_CANCELLED: Final = "cancelled"
STATUS_INTERRUPTED: Final = "interrupted"
STATUS_AWAITING_CLARIFICATION: Final = "awaiting_clarification"

# Terminal goal statuses a recovery pass may find in the history.
TERMINAL_GOAL_STATUSES: frozenset[str] = frozenset(
    {STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED}
)

_GOAL_INDEX_IN_FLIGHT: frozenset[str] = frozenset({STATUS_RUNNING, STATUS_INTERRUPTED})

_CE_TO_INDEX_STATUS: dict[str, str] = {
    "pending": STATUS_RUNNING,
    "active": STATUS_RUNNING,
    STATUS_AWAITING_CLARIFICATION: STATUS_AWAITING_CLARIFICATION,
    STATUS_COMPLETED: STATUS_COMPLETED,
    STATUS_FAILED: STATUS_FAILED,
    "suspended": STATUS_INTERRUPTED,
    "blocked": STATUS_INTERRUPTED,
    STATUS_CANCELLED: STATUS_CANCELLED,
    "validated": STATUS_COMPLETED,
}


def is_goal_index_in_flight(status: str) -> bool:
    """Return True when a checkpoint goal index entry is still in flight."""
    return status in _GOAL_INDEX_IN_FLIGHT


def map_ce_to_index_status(ce_status: str) -> str:
    """Map a CE ``GoalNode.status`` to the checkpoint ``GoalIndexEntry.status``.

    CE is the sole source of truth for goal lifecycle status (RFC-SDK-003 §6).
    The checkpoint index status is a derived read-through cache.
    """
    return _CE_TO_INDEX_STATUS.get(ce_status, STATUS_RUNNING)


def suggest_loop_checkpoint_status(
    *,
    loop_status: str,
    goal_index_statuses: list[str],
) -> LoopCheckpointStatus:
    """Suggest loop-level status from goal-index rows (recovery helper)."""
    if any(is_goal_index_in_flight(s) for s in goal_index_statuses):
        return STATUS_RUNNING
    if loop_status in (STATUS_IDLE, STATUS_RUNNING, STATUS_INTERRUPTED):
        return loop_status  # type: ignore[return-value]
    return STATUS_IDLE
