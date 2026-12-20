"""Shared goal-failed budget terminal (max iterations / rate limit).

One core owns the failure-terminal sequence: mark the goal record failed,
settle the checkpoint, build the replan result, emit the completion event.
`emit_max_iterations_terminal` (exhausted iterations) and
`emit_rate_limit_terminal` (consecutive rate-limit errors) differ only in
their narration text and ledger-pair detail — now expressed as parameters
instead of two near-identical bodies.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from soothe.sloop.state.schemas import PlanResult
from soothe.sloop.state.status_vocabulary import STATUS_FAILED, STATUS_IDLE
from soothe.sloop.utils.reflection import _default_agent_decision

if TYPE_CHECKING:
    from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext


async def emit_goal_failed_terminal(
    ctx: LoopRuntimeContext,
    *,
    reason: str,
    detail: str,
    next_action: str,
    count_consecutive_failure: bool = False,
) -> None:
    """Run the shared budget-terminal failure sequence and emit completion.

    Args:
        ctx: Loop runtime context.
        reason: Ledger-pair reason (`max_iterations` / `rate_limited`).
        detail: Human-readable detail for the goal-interrupted ledger pair.
        next_action: Narration line carried on the replan result.
        count_consecutive_failure: Bump the durable consecutive-failure metric
            (iteration exhaustion); rate-limit terminals keep their own counter.
    """
    from soothe.sloop.engine.completion.goal_interrupt_record import (
        append_goal_interrupted_ledger_pair,
    )

    state = ctx.loop_state
    goal_record = ctx.goal_record
    state_manager = ctx.state_manager
    checkpoint = ctx.checkpoint

    await append_goal_interrupted_ledger_pair(ctx, reason=reason, detail=detail)

    if goal_record is not None:
        goal_record.status = STATUS_FAILED
        goal_record.completed_at = datetime.now(UTC)
    checkpoint.status = STATUS_IDLE
    checkpoint.thread_health_metrics.last_goal_status = STATUS_FAILED
    if count_consecutive_failure:
        checkpoint.thread_health_metrics.consecutive_goal_failures += 1
    await state_manager.save(checkpoint)

    result: PlanResult = state.previous_plan or PlanResult(
        status="replan",
        plan_action="new",
        decision=_default_agent_decision(state.goal),
        evidence_summary=state.evidence_summary,
        goal_progress="none",
        next_action=next_action,
    )
    await ctx.emit(
        "completed",
        {"result": result, "step_results_count": len(state.step_results)},
    )


__all__: list[str] = ["emit_goal_failed_terminal"]
