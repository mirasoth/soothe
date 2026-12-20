"""Terminal handling when `max_iterations` is exhausted."""

from __future__ import annotations

import logging

from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
from soothe.sloop.stations.execute.budget_terminal import emit_goal_failed_terminal

logger = logging.getLogger(__name__)


async def emit_max_iterations_terminal(ctx: LoopRuntimeContext) -> None:
    """Emit failure completion after exhausting iterations."""
    state = ctx.loop_state
    logger.warning(
        "[⚠] Max iterations (%d) reached (progress=%s)",
        state.max_iterations,
        state.previous_plan.goal_progress if state.previous_plan else "none",
    )
    await emit_goal_failed_terminal(
        ctx,
        reason="max_iterations",
        detail=f"iteration limit {state.max_iterations} reached",
        next_action="I've hit the iteration limit; I'll pause here.",
        count_consecutive_failure=True,
    )
