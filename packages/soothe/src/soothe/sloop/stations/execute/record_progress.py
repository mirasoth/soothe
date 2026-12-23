"""Persist iteration and iteration-complete events."""

from __future__ import annotations

import logging
import time
from typing import Any

from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
from soothe.sloop.orchestrator.stations import FINALIZE
from soothe.sloop.utils.plan_action_text import resolve_plan_action_text

logger = logging.getLogger(__name__)


def _emit_pce(ctx: Any, kind: str, **payload: Any) -> None:
    """Fire-and-forget PCE event; emit_pce_event never raises."""
    from soothe.sloop.pce.events import emit_pce_event

    emit_pce_event(
        ctx.state_manager.loop_id,
        kind,
        goal_id=ctx.ce_goal_id,
        **payload,
    )


async def _emit_step_rail_events(
    ctx: LoopRuntimeContext,
    step_results: list[Any],
    decompose_parent_ids: set[str],
) -> None:
    """Emit step_completed/step_failed RailEvents after CE step feedback.

    Reads `ctx.rail_interpreter`; no-op when absent or no CE goal bound.
    Skips decomposing parent steps that stayed active (not marked
    complete/failed in CE). Handle failures are logged and swallowed so a
    rail rule error never blocks iteration persistence.

    Args:
        ctx: Loop runtime context carrying the rail interpreter.
        step_results: Step execution records from the just-finished wave.
        decompose_parent_ids: Step ids that queued decomposition proposals;
            their CE transitions were skipped, so skip their rail events too.
    """
    rail = ctx.rail_interpreter
    goal_id = ctx.ce_goal_id
    if rail is None or not goal_id:
        return
    from soothe.rails.interpreter import RailEvent

    for r in step_results:
        if r.step_id in decompose_parent_ids:
            continue
        event = RailEvent(
            name="step_completed" if r.success else "step_failed",
            job_id=goal_id,
            goal_id=goal_id,
            payload={
                "step_id": r.step_id,
                "success": r.success,
                "outcome": r.outcome,
                "error": r.error,
                "error_type": r.error_type,
                "duration_ms": r.duration_ms,
                "thread_id": r.thread_id,
            },
        )
        try:
            await rail.handle(event)
        except Exception:
            logger.warning(
                "[record_iteration] RailEvent %s handle failed for step %s",
                event.name,
                r.step_id,
                exc_info=True,
            )


async def attach_decompose_parent_execution(
    ce: Any,
    goal_id: str | None,
    record: Any,
) -> None:
    """Attach a decomposing parent's execution without the status flip.

    RECONCILE owns the parent's `decomposed` transition, so the parent must
    not be completed/failed here — but its `StepExecution` (an Eval parent's
    carries the `coverage_verdict`) is durable audit evidence. Without this
    attach, the verdict vanishes from the StepDAG and the next Eval round
    cannot see what the previous round already decided.
    Best-effort: failures log and never block the wave.
    """
    if ce is None or not goal_id:
        return
    try:
        from soothe.context.models import StepCloseReport
        from soothe.context.planning_step_planner import step_execution_from_record

        goal = await ce.get_goal(goal_id)
        node = goal.steps.nodes.get(record.step_id) if goal is not None else None
        if node is None:
            return
        node.execution = step_execution_from_record(record)
        if isinstance(record.outcome, dict):
            close_data = record.outcome.get("step_close_report")
            if close_data is not None:
                node.close_report = StepCloseReport.model_validate(close_data)
        ce.defer_save()
        logger.info(
            "[record_iteration] attached decomposing parent execution (step=%s)",
            record.step_id,
        )
    except Exception:
        logger.warning(
            "[record_iteration] decomposing parent execution attach failed (step=%s)",
            record.step_id,
            exc_info=True,
        )


async def node_record_iteration(ctx: LoopRuntimeContext, _state: dict[str, Any]) -> dict[str, Any]:
    """Checkpoint persist + iteration_completed emission; advance iteration counter."""
    state = ctx.loop_state
    state_manager = ctx.state_manager
    goal_record = ctx.goal_record
    plan_manager = ctx.plan_manager

    plan_result = ctx.scratch.plan_result
    decision = ctx.scratch.decision
    step_results = ctx.scratch.step_results
    perf_start = ctx.scratch.iteration_perf_start or time.perf_counter()

    if plan_result is None or decision is None:
        logger.error("[record_iteration] missing plan or decision on scratch")
        await ctx.emit(
            "fatal_error",
            {"error": "Record iteration without plan/decision", "step_id": ""},
        )
        return {"last_outcome": "fatal"}

    # RFC-624 Phase 4: async step feedback + CE persistence.
    # RFC-904: steps that queued a DecompositionProposal stay active until
    # RECONCILE marks them `decomposed` — do not complete_step those ids.
    decompose_parent_ids = {
        getattr(p, "parent_step_id", None) for p in (ctx.scratch.decompose_proposals or [])
    }
    decompose_parent_ids.discard(None)

    # Record step outcomes in the plan DAG
    plan_manager.record_step_outcomes(
        [r for r in step_results if r.step_id not in decompose_parent_ids]
    )

    if ctx.ce is not None:
        try:
            from soothe.context.models import StepCloseReport
            from soothe.context.planning_step_planner import step_execution_from_record

            for r in step_results:
                if r.step_id in decompose_parent_ids:
                    logger.info(
                        "[record_iteration] skip CE complete for decomposing parent %s",
                        r.step_id,
                    )
                    # IG-843: the verdict-bearing execution still lands on the
                    # node (no status flip) so later rounds can read it.
                    await attach_decompose_parent_execution(ctx.ce, ctx.ce_goal_id, r)
                    continue
                execution = step_execution_from_record(r)
                if ctx.ce_goal_id and isinstance(r.outcome, dict):
                    close_data = r.outcome.get("step_close_report")
                    if close_data is not None:
                        goal = await ctx.ce.get_goal(ctx.ce_goal_id)
                        if goal is not None and r.step_id in goal.steps.nodes:
                            close_report = StepCloseReport.model_validate(close_data)
                            goal.steps.nodes[r.step_id].close_report = close_report
                            _emit_pce(
                                ctx,
                                "close_report_filed",
                                step_id=r.step_id,
                                requires_eval=bool(close_report.requires_eval),
                            )
                if r.success:
                    await ctx.ce.complete_step(ctx.ce_goal_id, r.step_id, execution)
                else:
                    await ctx.ce.fail_step(ctx.ce_goal_id, r.step_id, execution)
                # RFC-SLP-005: terminal events fire after the CE status
                # flip so the PCE snapshot sees committed state.
                _emit_pce(
                    ctx,
                    "step_completed" if r.success else "step_failed",
                    step_id=r.step_id,
                    tool_count=getattr(r, "tool_call_count", None),
                    duration_ms=getattr(r, "duration_ms", None),
                )
            await ctx.ce.save()
            if ctx.ce_goal_id:
                ctx.ce.increment_iteration(ctx.ce_goal_id)
        except Exception:
            logger.warning("[record_iteration] CE step feedback failed", exc_info=True)

    # RFC-231 LoopRail: emit step_completed/step_failed RailEvents so rail
    # rules can react to per-step outcomes (e.g. complete_job, review/qa
    # transitions). Reads `ctx.rail_interpreter`; no-op when unbound.
    await _emit_step_rail_events(ctx, step_results, decompose_parent_ids)

    iteration_completed = state.iteration
    state.iteration += 1
    state.total_duration_ms += int((time.perf_counter() - perf_start) * 1000)
    ctx.scratch.iteration_perf_start = None

    await state_manager.record_iteration(
        goal_record=goal_record,
        iteration=iteration_completed,
        plan_result=plan_result,
        decision=decision,
        step_results=step_results,
        state=state,
        working_memory=state.working_memory,
    )

    plan_action_text = resolve_plan_action_text(plan_result)

    await ctx.emit(
        "iteration_completed",
        {
            "iteration": iteration_completed,
            "status": plan_result.status,
            "progress": plan_result.goal_progress,
            "next_action": plan_action_text,
        },
    )

    ready_after = decision.get_ready_steps(state.dependency_completion_ids())
    if ready_after:
        logger.info(
            "[→] %d step(s) remaining in current plan; next cycle will re-reason",
            len(ready_after),
        )
    state.current_decision = decision

    # RFC-624 Phase 4 Step 5: record action + previous_plan on CE goal
    if ctx.ce is not None and ctx.ce_goal_id:
        try:
            if plan_action_text:
                ctx.ce.record_action(ctx.ce_goal_id, plan_action_text)
            ctx.ce.set_previous_plan(ctx.ce_goal_id, plan_result)
        except Exception:
            logger.debug(
                "[record_iteration] CE record_action/set_previous_plan failed", exc_info=True
            )

    # RFC-226: terminal one-step fast-exit — when the plan asserts that its
    # single step IS the goal completion, route straight to finalize.
    terminal = bool(getattr(plan_result, "terminal_after_execute", False))

    # Both "continue" and "replan" status cycle back to iteration_gate for next iteration
    # The iteration_gate will check iteration limit and route accordingly
    return {
        "last_outcome": "continue",
        "after_record_route": FINALIZE if terminal else "",
    }
