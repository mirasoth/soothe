"""Goal completion branch."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import time
from typing import Any

from soothe.config.models import CompletionRulesConfig
from soothe.context.planning_models import CompletionStrategy
from soothe.sloop.engine.completion.goal_completion_output import (
    reconcile_synthesis_with_step_ledger,
)
from soothe.sloop.engine.completion.synthesis import (
    SynthesisGenerator,
    generate_user_fallback_summary,
)
from soothe.sloop.orchestrator.phase_status import emit_plan_phase_status
from soothe.sloop.orchestrator.runtime_context import (
    INTERACTION_MODE_AGENT,
    INTERACTION_MODE_ASK,
    INTERACTION_MODE_PLAN,
    LoopRuntimeContext,
)
from soothe.sloop.orchestrator.stations import AFTER_RECORD_ROUTES
from soothe.sloop.state.schemas import FollowOn, LoopState, mint_follow_on
from soothe.sloop.state.status_vocabulary import (
    STATUS_AWAITING_CLARIFICATION,
    STATUS_COMPLETED,
)
from soothe.sloop.utils.goal_text import resolve_user_request
from soothe.sloop.utils.messages import (
    LoopAIMessage,
    LoopHumanMessage,
    last_step_output_content,
)
from soothe.sloop.utils.stream_normalize import iter_messages_for_act_aggregation
from soothe.sloop.utils.token_usage_breakdown import TokenUsageAccumulator
from soothe.utils.goal_completion_stream import (
    GoalCompletionAccumState,
    resolve_goal_completion_text,
    update_goal_completion_from_message,
)

logger = logging.getLogger(__name__)


def _terminal_iteration_accounting(
    state: LoopState, graph_state: dict[str, Any]
) -> tuple[bool, int]:
    """Terminal-bootstrap iteration accounting (single source).

    `record_progress` already checkpointed this cycle when the last hop routed
    to a terminal station (`after_record_route` in `AFTER_RECORD_ROUTES`), so
    the terminal must not double-count. Returns
    `(iteration_already_recorded, iteration_completed)`; advances
    `state.iteration` only on the not-yet-recorded path.
    """
    if graph_state.get("after_record_route") in AFTER_RECORD_ROUTES:
        return True, max(state.iteration - 1, 0)
    iteration_completed = state.iteration
    state.iteration += 1
    return False, iteration_completed


_GOAL_FINALIZE_STATUS_LABEL = "Finalizing goal"

_DEFAULT_COMPLETION_RULES = CompletionRulesConfig()

_GOAL_COMPLETION_LEDGER_HUMAN_BASE = (
    "Produce the final user-facing response summarizing the outcome. "
    "Keep code, paths, and quoted literals unchanged."
)


def _goal_completion_ledger_human_content() -> str:
    """Human ledger line for goal completion (synthesis prompt; all complexities)."""
    return (
        _GOAL_COMPLETION_LEDGER_HUMAN_BASE
        + " Use the same primary natural language as the user's request."
    )


async def _finalize_ce_goal_if_unparked(ctx: LoopRuntimeContext) -> bool:
    """Complete the CE goal unless it is parked for an unanswered ask.

    Park invariant: a CE goal in ``awaiting_clarification`` holds an
    unanswered, human-deferred clarification; completing it (the state
    machine allows the transition) would orphan the pending ask — the answer
    would then find no resumable goal and degrade to an empty-context
    continuation (bf99 incident). The park is cleared by the answer path
    (``resolve_clarification``), so seeing it here means the
    completion raced the ask and must hold.

    Returns:
        `True` when the goal is parked and completion was refused.
    """
    ce = ctx.ce
    goal_id = ctx.ce_goal_id
    if ce is None or not goal_id:
        return False
    get_goal = getattr(ce, "get_goal", None)
    if callable(get_goal):
        try:
            goal = await get_goal(goal_id)
        except Exception:
            logger.warning(
                "[goal_completion] CE get_goal failed for park check (goal=%s)",
                goal_id,
                exc_info=True,
            )
            goal = None
        if goal is not None and getattr(goal, "status", None) == STATUS_AWAITING_CLARIFICATION:
            logger.warning(
                "[goal_completion] CE goal %s is parked awaiting clarification; "
                "refusing to complete — holding the park for the pending ask",
                goal_id,
            )
            return True
    await ce.finalize_goal(goal_id, status=STATUS_COMPLETED)
    return False


def _append_goal_completion_ledger_pair(
    *,
    state: LoopState,
    iteration_completed: int,
    action: CompletionStrategy,
    final_output: str | None,
    context_engine: Any | None = None,
) -> None:
    """Append Human–AI pair for the goal completion report.

    Every completion strategy (`synthesize`, `ledger_direct`) writes
    an independent `goal_completion` unit so the ledger has one canonical terminal
    report per goal regardless of how the text was produced.

    Args:
        state: Loop state whose `loop_messages` list is extended.
        iteration_completed: Iteration index that just finished (before `state.iteration` bump).
        action: Completion strategy used for this goal (logged at record sites only).
        final_output: Final user-visible text (may be empty).
        context_engine: ContextEngine instance for direct LedgerManager writes.
    """
    from soothe.sloop.utils.messages import _record_ledger_message

    _ = action
    text = (final_output or "").strip()
    if not text:
        return
    human_msg = LoopHumanMessage(
        content=_goal_completion_ledger_human_content(),
        thread_id=state.thread_id,
        iteration=iteration_completed,
        goal_summary=(state.goal[:200] if state.goal else None),
        workspace=state.workspace,
        phase="goal_completion",
    )
    ai_msg = LoopAIMessage(
        content=text,
        thread_id=state.thread_id,
        iteration=iteration_completed,
        phase="goal_completion",
    )
    _record_ledger_message(context_engine, human_msg, "goal_completion")
    _record_ledger_message(context_engine, ai_msg, "goal_completion")


_GOAL_COMPLETION_TAIL_PERSIST_TIMEOUT_SECONDS = 120.0


async def _ledger_reconciliation_background(
    *,
    final_output: str,
    state: LoopState,
    iteration_completed: int,
    action: CompletionStrategy,
    context_engine: Any | None,
) -> None:
    """Fire-and-forget: reconcile synthesis with step ledger, then append the goal-completion ledger pair.

    This runs after the ``completed`` wire event so the user-visible result
    is not blocked by ledger work. Errors are logged and swallowed; the
    ledger is best-effort relative to the wire event.

    Args:
        final_output: Synthesis text to reconcile.
        state: Loop state whose ``loop_messages`` list is extended.
        iteration_completed: Iteration index that just finished.
        action: Completion strategy used for this goal.
        context_engine: ContextEngine instance for direct LedgerManager writes.
    """
    try:
        reconciled = reconcile_synthesis_with_step_ledger(
            final_output,
            loop_messages=await state.get_loop_messages(),
        )
    except Exception:
        logger.warning(
            "[goal_completion] ledger reconciliation failed",
            exc_info=True,
        )
        reconciled = final_output
    _append_goal_completion_ledger_pair(
        state=state,
        iteration_completed=iteration_completed,
        action=action,
        final_output=reconciled,
        context_engine=context_engine,
    )


async def _goal_completion_tail_persistence(
    *,
    context_engine: Any | None,
    state_manager: Any,
    goal_record: Any,
    loop_id: str,
) -> list[str]:
    """Persist CE + checkpoint tail state after the `completed` wire event."""
    failures: list[str] = []
    unified_pg = getattr(state_manager, "_backend_type", None) == "postgresql"

    try:
        await state_manager.finalize_goal_in_memory(goal_record)
    except Exception as exc:
        failures.append(f"checkpoint_finalize:{type(exc).__name__}")
        logger.warning(
            "Goal-completion in-memory finalize failed for loop %s",
            loop_id,
            exc_info=True,
        )
        return failures

    if unified_pg:
        dag = None
        ledger: list[dict[str, Any]] | None = None
        if context_engine is not None:
            try:
                dag, ledger = context_engine.persistence_snapshot()
            except Exception as exc:
                failures.append(f"ce_snapshot:{type(exc).__name__}")
                logger.warning(
                    "Goal-completion CE snapshot failed for loop %s",
                    loop_id,
                    exc_info=True,
                )
        try:
            result = await state_manager.persist_goal_boundary_durable(
                dag=dag,
                ledger=ledger,
            )
            if not result.ok:
                failures.extend(result.failures)
        except Exception as exc:
            failures.append(f"goal_boundary:{type(exc).__name__}")
            logger.warning(
                "Goal-completion durable persist failed for loop %s",
                loop_id,
                exc_info=True,
            )
        return failures

    # SQLite: separate CE save and checkpoint flush.
    if context_engine is not None:
        try:
            await context_engine.save()
        except Exception as exc:
            failures.append(f"ce_save:{type(exc).__name__}")
            logger.warning(
                "Goal-completion CE save failed for loop %s",
                loop_id,
                exc_info=True,
            )
    try:
        checkpoint = getattr(state_manager, "_checkpoint", None)
        if checkpoint is not None:
            await state_manager.save(checkpoint)
        await state_manager.force_flush()
    except Exception as exc:
        failures.append(f"checkpoint_finalize:{type(exc).__name__}")
        logger.warning(
            "Goal-completion checkpoint flush failed for loop %s",
            loop_id,
            exc_info=True,
        )
    return failures


def _start_goal_completion_tail_persistence(
    ctx: LoopRuntimeContext,
    *,
    goal_record: Any,
) -> None:
    """Start tail persistence without blocking the `completed` wire event."""
    loop_id = str(getattr(ctx.state_manager, "loop_id", "unknown"))

    async def _run_tail() -> None:
        failures = await _goal_completion_tail_persistence(
            context_engine=ctx.ce,
            state_manager=ctx.state_manager,
            goal_record=goal_record,
            loop_id=loop_id,
        )
        if failures:
            logger.warning(
                "Goal-completion tail persistence incomplete for loop %s (%s)",
                loop_id,
                ", ".join(failures),
            )

    prior = ctx.tail_persistence_task
    if prior is not None and not prior.done():

        async def _run_chained() -> None:
            logger.info(
                "Chaining goal-completion tail persistence for loop %s",
                loop_id,
            )
            try:
                await asyncio.shield(prior)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(
                    "Prior goal-completion tail persistence failed for loop %s",
                    loop_id,
                    exc_info=True,
                )
            await _run_tail()

        ctx.tail_persistence_task = asyncio.create_task(
            _run_chained(),
            name=f"goal-tail-persist-{loop_id[:12]}",
        )
        return

    ctx.tail_persistence_task = asyncio.create_task(
        _run_tail(),
        name=f"goal-tail-persist-{loop_id[:12]}",
    )


async def await_goal_completion_tail_persistence(
    ctx: LoopRuntimeContext | None,
    *,
    timeout_seconds: float = _GOAL_COMPLETION_TAIL_PERSIST_TIMEOUT_SECONDS,
) -> None:
    """Drain ledger reconciliation and tail persistence before `StrangeLoopStateManager.close()`.

    The ledger reconciliation task (JIU-02) must finish before tail
    persistence snapshots the ledger to disk, so it is awaited first.
    """
    if ctx is None:
        return

    # JIU-02: drain the fire-and-forget ledger reconciliation task first so
    # the goal_completion ledger pair is in ``loop_messages`` before the
    # tail persistence snapshot runs.
    ledger_task = ctx.ledger_reconciliation_task
    if ledger_task is not None and not ledger_task.done():
        try:
            await asyncio.wait_for(
                asyncio.shield(ledger_task),
                timeout=timeout_seconds,
            )
        except TimeoutError:
            logger.warning(
                "Goal-completion ledger reconciliation timed out after %.0fs for loop %s; cancelling",
                timeout_seconds,
                ctx.state_manager.loop_id,
            )
            ledger_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ledger_task
        except Exception:
            logger.debug(
                "Goal-completion ledger reconciliation failed for loop %s",
                ctx.state_manager.loop_id,
                exc_info=True,
            )

    task = ctx.tail_persistence_task
    if task is None or task.done():
        return

    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
    except TimeoutError:
        logger.warning(
            "Goal-completion tail persistence timed out after %.0fs for loop %s; cancelling",
            timeout_seconds,
            ctx.state_manager.loop_id,
        )
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    except Exception:
        logger.debug(
            "Goal-completion tail persistence failed for loop %s",
            ctx.state_manager.loop_id,
            exc_info=True,
        )


async def _finalize_plan_mode_approve(
    ctx: LoopRuntimeContext,
    *,
    graph_state: dict[str, Any],
    plan_result: Any,
    goal_record: Any,
) -> dict[str, Any]:
    """Terminal completion for a plan-mode approve (Bug #5).

    The plan-mode goal's sole purpose was to produce a plan; the plan body is
    already the terminal ledger entry (recorded by
    `_record_plan_completion_ledger` at plan-draft time in `node_plan_review`).
    So this path skips goal-completion synthesis, the `goal_completion`
    Human/AI ledger pair, and any `full_output` — the user must NOT see a
    summary here. Only the follow-on exec goal (enqueued by the daemon from
    the `follow_on` signal carried on the `completed` event) should
    produce a user-facing summary.

    Keeps the bookkeeping the rest of `node_goal_completion` does: iteration
    checkpoint, state clear, CE goal finalization, tail persistence, and the
    `completed` wire event (carrying `follow_on`).
    """
    state = ctx.loop_state
    state_manager = ctx.state_manager

    logger.info(
        "[finalize] plan-mode approve completion (no summary) loop_id=%s iteration=%s",
        state_manager.loop_id,
        state.iteration,
    )

    state.previous_plan = plan_result
    iteration_already_recorded, iteration_completed = _terminal_iteration_accounting(
        state, graph_state
    )

    state.clear_goal_state()
    ctx.scratch.decision = None
    ctx.scratch.step_results = []
    ctx.scratch.plan_result = None
    logger.debug(
        "[goal_completion] Cleared goal state for plan-mode approve (iter=%d)",
        iteration_completed,
    )

    if not iteration_already_recorded:
        await state_manager.record_iteration(
            goal_record=goal_record,
            iteration=iteration_completed,
            plan_result=plan_result,
            decision=None,
            step_results=[],
            state=state,
            working_memory=None,
        )

    ce_goal_parked = False
    if ctx.ce is not None:
        try:
            ce_goal_parked = await _finalize_ce_goal_if_unparked(ctx)
        except Exception:
            logger.warning("[goal_completion] CE goal finalization failed", exc_info=True)

    # No synthesis, no ``goal_completion`` ledger pair, no ``full_output``.
    # The plan body already in the ledger is this goal's terminal record.
    # Empty ``full_output`` + ``skip_goal_completion_wire_duplicate`` ensures
    # the runner surfaces nothing to the user; ``follow_on`` is carried
    # so the daemon enqueues the exec goal after this goal terminates.
    #
    # RFC-LOOP-031 D8: while the CE goal is parked on an unanswered ask the
    # handoff is withheld — the daemon must not start an exec goal for a goal
    # whose question is still open.
    updated_result = plan_result.model_copy(
        update={
            "full_output": "",
            "status": "done",
            "evidence_summary": "",
            "follow_on": (None if ce_goal_parked else getattr(ctx.scratch, "follow_on", None)),
        }
    )
    await ctx.emit(
        "completed",
        {
            "result": updated_result,
            "step_results_count": 0,
            "skip_goal_completion_wire_duplicate": True,
            "total_tokens_used": state.total_tokens_used,
            "token_usage_source": state.token_usage_source(),
        },
    )

    logger.info(
        "Plan-mode goal completed (no summary): iterations=%d action=plan_mode_approve",
        state.iteration,
    )

    _start_goal_completion_tail_persistence(ctx, goal_record=goal_record)
    gc.collect()
    return {"last_outcome": "completed"}


async def _finalize_plan_mode_reject(
    ctx: LoopRuntimeContext,
    *,
    goal_record: Any,
) -> dict[str, Any]:
    """Terminal path for a rejected plan: end the goal with no report.

    The operator discarded the plan, so there is nothing to summarize: no
    completion synthesis, no `goal_completion` ledger pair, and no
    user-facing output. Only the bookkeeping that returns the loop to idle
    runs — CE goal termination, the terminal wire event, and tail persistence.
    """
    from soothe.sloop.state.schemas import PlanResult

    state = ctx.loop_state
    logger.info(
        "[finalize] plan rejected (no report) loop_id=%s iteration=%s",
        ctx.state_manager.loop_id,
        state.iteration,
    )

    state.clear_goal_state()
    ctx.scratch.decision = None
    ctx.scratch.step_results = []
    ctx.scratch.plan_result = None
    ctx.scratch.plan_rejected = False

    if ctx.ce is not None:
        try:
            await ctx.ce.finalize_goal(ctx.ce_goal_id, status="cancelled")
        except Exception:
            logger.warning("[goal_completion] CE goal cancel failed", exc_info=True)

    # Empty ``full_output`` plus the skip flag keeps the wire silent; the event
    # itself is what ends the turn and releases the loop. ``next_action`` is the
    # terminal card's one-line label, not a report.
    await ctx.emit(
        "completed",
        {
            "result": PlanResult(
                status="done",
                goal_progress="none",
                next_action="Plan rejected.",
                full_output="",
            ),
            "step_results_count": 0,
            "skip_goal_completion_wire_duplicate": True,
            "total_tokens_used": state.total_tokens_used,
            "token_usage_source": state.token_usage_source(),
        },
    )

    _start_goal_completion_tail_persistence(ctx, goal_record=goal_record)
    gc.collect()
    return {"last_outcome": "completed"}


def _toolless_single_leaf(nodes: dict[str, Any] | None) -> bool:
    """True when the goal ran as one completed step with zero tool calls.

    Conversational turns finish this way; their streamed answer is already the
    final user-facing reply, so report validation would only add latency.
    """
    if not nodes or len(nodes) != 1:
        return False
    node = next(iter(nodes.values()))
    if getattr(node, "status", None) != "completed" or getattr(node, "parent_step_id", None):
        return False
    execution = getattr(node, "execution", None)
    if execution is None:
        return False
    return not getattr(execution, "tool_call_count", 0) and not getattr(
        execution, "subagent_task_completions", 0
    )


def _completion_rules_from(strange_loop: Any) -> CompletionRulesConfig:
    """Return the configured completion rules, or the built-in defaults."""
    config = getattr(strange_loop, "config", None)
    loop = getattr(getattr(config, "agent", None), "loop", None)
    rules = getattr(getattr(loop, "rules", None), "completion", None)
    return rules if isinstance(rules, CompletionRulesConfig) else _DEFAULT_COMPLETION_RULES


def _simple_verified_leaf(
    nodes: dict[str, Any] | None,
    rules: CompletionRulesConfig = _DEFAULT_COMPLETION_RULES,
) -> bool:
    """True when one tool-backed deliverable step is safe to pass through.

    Report validation rejects a step recap as a goal report. A single completed
    root leaf without failures, decomposition dependencies or subagent work has
    no other deliverable text, so the recap is the report and the classifier
    would only add latency.

    Args:
        nodes: CE step DAG nodes for the goal.
        rules: Structural caps shared with the completion strategy.

    Returns:
        Whether the DAG is a single verified deliverable leaf.
    """
    if not nodes:
        return False
    if any(getattr(n, "status", None) == "failed" for n in nodes.values()):
        return False
    deliverables = [n for n in nodes.values() if getattr(n, "kind", "") != "eval"]
    if len(deliverables) != 1:
        return False
    node = deliverables[0]
    if getattr(node, "status", None) != "completed" or getattr(node, "parent_step_id", None):
        return False
    if getattr(node, "dependencies", None):
        return False
    execution = getattr(node, "execution", None)
    if execution is None or getattr(execution, "subagent_task_completions", 0):
        return False
    outcome = getattr(execution, "outcome", None)
    if isinstance(outcome, dict) and outcome.get("prior_ai_output"):
        return False
    tool_calls = int(getattr(execution, "tool_call_count", 0) or 0)
    max_calls = rules.ledger_direct_passthrough_max_tool_calls
    if max_calls <= 0 or tool_calls > max_calls:
        return False
    return True


def _answered_follow_on(
    ctx: LoopRuntimeContext, *, interaction_mode: str = "agent"
) -> FollowOn | None:
    """Mint the user-confirmed follow-on from a consumed clarification answer.

    A goal that finalizes right after consuming a parked clarification may
    have dropped the operator's directive — the resumed step replays the
    original task and the answer never becomes work (loop d03a). Mint a
    user-confirmed handoff so the client follow-up bar decides; goals that
    keep dispatching work after the answer mint nothing (the stash is
    dropped at the first non-eval DISPATCH claim beyond the answer-time
    snapshot).

    The prompt is self-contained — origin goal text plus one Q&A block per
    answer — and `origin_mode` carries the producing goal's mode so the
    client bar seeds a mode-faithful default.
    """
    handoff = getattr(ctx, "clarification_handoff_answer", None)
    if not handoff:
        return None
    questions = [str(q).strip() for q in (handoff.get("questions") or [])]
    answers = [str(a).strip() for a in (handoff.get("answers") or [])]
    if not any(answers):
        return None
    loop_state = getattr(ctx, "loop_state", None)
    origin = resolve_user_request(loop_state) if loop_state is not None else ""
    blocks = [
        f"Q: {questions[i] if i < len(questions) and questions[i] else '(unrecorded question)'}\n"
        f"A: {a}"
        for i, a in enumerate(answers)
        if a
    ]
    answer_block = (
        "Clarification answered by the operator mid-goal "
        "(apply these decisions; do not re-ask):\n" + "\n".join(blocks)
    )
    goal_prompt = f"{origin}\n\n{answer_block}" if origin else answer_block
    mode = (
        interaction_mode
        if interaction_mode in (INTERACTION_MODE_AGENT, INTERACTION_MODE_PLAN, INTERACTION_MODE_ASK)
        else INTERACTION_MODE_AGENT
    )
    return mint_follow_on(goal_prompt, origin_mode=mode)


async def node_goal_completion(
    ctx: LoopRuntimeContext, graph_state: dict[str, Any]
) -> dict[str, Any]:
    """Finalize goal when goal execution reports `done` (record iteration, synthesis, emit completed).

    Clear all pending execution state to prevent task leakage into next query.
    When goal completion happens, any pending decision, step_results, or working memory
    from this query must be cleared so the next query starts fresh.
    """
    strange_loop = ctx.strange_loop
    state = ctx.loop_state
    state_manager = ctx.state_manager
    goal_record = ctx.goal_record
    plan_manager = ctx.plan_manager

    logger.info(
        "[finalize] goal_completion start loop_id=%s iteration=%s",
        state_manager.loop_id,
        state.iteration,
    )

    # A rejected plan terminates before any completion work: there is no plan
    # result to report on and the user asked for none.
    if getattr(ctx.scratch, "plan_rejected", False):
        return await _finalize_plan_mode_reject(ctx, goal_record=goal_record)

    plan_result = ctx.scratch.plan_result
    if plan_result is None:
        logger.error("[goal_completion] missing scratch.plan_result")
        await ctx.emit(
            "fatal_error",
            {"error": "Goal completion reached without plan result", "step_id": ""},
        )
        return {"last_outcome": "fatal"}

    await emit_plan_phase_status(ctx, label=_GOAL_FINALIZE_STATUS_LABEL)

    # Bug #5: plan-mode approve terminates the plan-mode goal WITHOUT a
    # goal-completion synthesis summary. The plan body is already the terminal
    # ledger entry (recorded by ``_record_plan_completion_ledger`` at
    # plan-draft time in ``node_plan_review``); only the follow-on exec goal
    # (enqueued by the daemon from ``follow_on``) should produce a
    # user-facing summary. ``follow_on`` is set only by
    # ``handle_plan_mode_review_answer`` on approve; None for every other
    # completion path (including the exec goal itself, whose scratch starts
    # fresh). Short-circuit here before constructing the SynthesisGenerator.
    follow_on = getattr(ctx.scratch, "follow_on", None)
    if follow_on is not None:
        return await _finalize_plan_mode_approve(
            ctx,
            graph_state=graph_state,
            plan_result=plan_result,
            goal_record=goal_record,
        )

    perf_start = ctx.scratch.iteration_perf_start or time.perf_counter()

    state.previous_plan = plan_result
    # RFC-226 terminal bootstrap: record_iteration already checkpointed this cycle.
    iteration_already_recorded, iteration_completed = _terminal_iteration_accounting(
        state, graph_state
    )
    if iteration_already_recorded:
        logger.debug(
            "[goal_completion] Skipping duplicate iteration checkpoint (terminal bootstrap, iter=%d)",
            iteration_completed,
        )
    else:
        state.total_duration_ms += int((time.perf_counter() - perf_start) * 1000)
    ctx.scratch.iteration_perf_start = None

    # RFC-624 Phase 4 Stage 2: No longer snapshot/restore step_results.
    # When CE is bound, state.step_results property reads from CE DAG,
    # which retains step data after finalize_goal(). Clear caches only.
    # When CE is not bound (tests), synthesis reads from cache directly.
    pre_clear_step_results = list(state.step_results)  # for metrics logging only

    state.clear_goal_state()
    ctx.scratch.decision = None
    ctx.scratch.step_results = []
    ctx.scratch.plan_result = None
    logger.debug(
        "[goal_completion] Cleared goal state for next query (iteration=%d)",
        iteration_completed,
    )

    if not iteration_already_recorded:
        await state_manager.record_iteration(
            goal_record=goal_record,
            iteration=iteration_completed,
            plan_result=plan_result,
            decision=None,  # Explicitly None - no pending decision
            step_results=[],  # Empty - no pending steps (state cleared)
            state=state,
            working_memory=None,  # Working memory cleared
        )

    synthesis_gen = SynthesisGenerator(
        strange_loop.goal_synthesis_model(),
        strange_loop.core_agent,
        strange_loop.config,
        loop_id=ctx.state_manager.loop_id,
    )

    action = plan_manager.determine_completion_strategy(
        state,
        plan_result,
    )

    # RFC-624 Phase 4: in-memory goal finalization only; disk persist runs after ``completed``.
    if ctx.ce is not None:
        try:
            await _finalize_ce_goal_if_unparked(ctx)
        except Exception:
            logger.warning("[goal_completion] CE goal finalization failed", exc_info=True)

    # Build the completion DAG report after CE finalization so goal status reflects
    # terminal state instead of the pre-finalization "active" snapshot.
    dag_report = plan_manager.format_completion_dag_report().strip()
    if dag_report:
        logger.info(
            "[goal_completion] Planning DAG at goal end (action=%s thread_id=%s):\n%s",
            action.value,
            state.thread_id,
            dag_report,
        )
    else:
        logger.debug(
            "[goal_completion] No unified plan DAG nodes to log (action=%s thread_id=%s)",
            action.value,
            state.thread_id,
        )

    final_output = None
    ledger_fallback_text: str | None = None
    used_synthesis_fallback = False

    if action == CompletionStrategy.LEDGER_DIRECT:
        goal_steps = None
        if ctx.ce is not None and ctx.ce_goal_id:
            try:
                _goal = await ctx.ce.get_goal(ctx.ce_goal_id)
                if _goal is not None:
                    goal_steps = _goal.steps.nodes
            except Exception:
                logger.warning("[goal_completion] CE goal steps read failed", exc_info=True)

        final_output = last_step_output_content(state, goal_steps)
        if not (final_output or "").strip():
            logger.info(
                "Goal completion: ledger_direct empty; falling back to synthesis",
            )
            action = CompletionStrategy.SYNTHESIZE
            final_output = None
        else:
            from soothe.sloop.engine.completion.report_validation_typesafe import (
                validate_report_typesafe,
            )

            step_kind = None
            prior_output = None
            if goal_steps:
                _completed = [
                    n for n in goal_steps.values() if getattr(n, "status", None) == "completed"
                ]
                if _completed:
                    _completed.sort(
                        key=lambda n: (getattr(n, "plan_iteration", 0), getattr(n, "id", "")),
                        reverse=True,
                    )
                    step_kind = str(getattr(_completed[0], "kind", "") or "") or None
                    _outcome = getattr(getattr(_completed[0], "execution", None), "outcome", None)
                    if isinstance(_outcome, dict):
                        prior_output = str(_outcome.get("prior_ai_output") or "") or None

            bypass_validation = _toolless_single_leaf(goal_steps) or _simple_verified_leaf(
                goal_steps, _completion_rules_from(strange_loop)
            )
            if bypass_validation:
                logger.info(
                    "Goal completion: action=ledger_direct passthrough (structural leaf) chars=%d",
                    len(final_output),
                )
            else:
                # RFC-SLP-005: latest unconsumed PCE signal joins the
                # validation context so skipped-Eval goals are not unverified.
                pce_signal_summary = None
                unconsumed = [s for s in _goal.coverage_signals if s.consumed_by is None]
                if unconsumed:
                    latest = unconsumed[-1]
                    pce_signal_summary = (
                        f"kind={latest.kind} conf={latest.confidence:.2f} source={latest.source}"
                    )
                    # Consume through the same signal API root_eval uses — no
                    # side-channel mutation of the CE goal's signal list.
                    from soothe.sloop.eval.coverage_gate import consume_signals

                    consume_signals(_goal, "finalize", [latest])
                report_valid = await validate_report_typesafe(
                    user_goal=state.goal or "",
                    step_output=final_output,
                    step_kind=step_kind,
                    prior_output=prior_output,
                    pce_signal=pce_signal_summary,
                    soothe_config=strange_loop.config,
                )
            if not bypass_validation:
                if report_valid is False:
                    logger.info(
                        "Goal completion: report validation=invalid; falling back to synthesis",
                    )
                    # Prefer the rejected report over the stub if synthesis stalls.
                    ledger_fallback_text = final_output
                    action = CompletionStrategy.SYNTHESIZE
                    final_output = None
                elif report_valid is True:
                    logger.info(
                        "Goal completion: action=ledger_direct passthrough (validated) chars=%d",
                        len(final_output),
                    )
                else:
                    # RFC-SLP-004 fail-safe: unavailable/untrusted verdict -> synthesize.
                    logger.info(
                        "Goal completion: report validation unavailable; falling back to synthesis",
                    )
                    ledger_fallback_text = final_output
                    action = CompletionStrategy.SYNTHESIZE
                    final_output = None

    if action == CompletionStrategy.SYNTHESIZE:
        # RFC-624 Phase 4 Stage 2: No restore needed.
        # state.step_results property reads from CE DAG when bound.
        # Synthesis projection reads state.step_results which queries CE.
        logger.info("Goal completion: action=synthesis starting stream")
        accum = GoalCompletionAccumState()
        usage_accum = TokenUsageAccumulator()
        tokens_before_synthesis = state.total_tokens_used
        chunk_count = 0

        async for inner in synthesis_gen.generate_synthesis(
            state.goal, state, fallback_text=ledger_fallback_text
        ):
            chunk_count += 1
            usage_accum.observe(inner)
            for msg in iter_messages_for_act_aggregation(inner):
                update_goal_completion_from_message(accum, msg)
            await ctx.emit("stream_event", inner)

        # Synthesis is a direct LLM call on an isolated checkpoint thread; its
        # usage chunk never reaches the execute-wave accumulator.
        synthesis_usage = usage_accum.snapshot()
        if synthesis_usage:
            observed_total = int(synthesis_usage.get("total_tokens") or 0)
            already_counted = max(0, state.total_tokens_used - tokens_before_synthesis)
            added = max(0, observed_total - already_counted)
            state.total_tokens_used += added
            logger.info(
                "Synthesis tokens: observed=%d already_counted=%d added=%d",
                observed_total,
                already_counted,
                added,
            )

        final_output = resolve_goal_completion_text(accum)

        logger.info(
            "Synthesis stream: chunks=%d ai_msgs=%d chars=%d",
            chunk_count,
            accum.ai_msg_count,
            len(final_output or ""),
        )

        if not (final_output or "").strip():
            used_synthesis_fallback = True
            final_output = generate_user_fallback_summary(state, plan_result)
            logger.info(
                "Goal completion: synthesis fallback chars=%d",
                len(final_output or ""),
            )

    # JIU-02: Seed evidence_summary and emit ``completed`` immediately.
    # Ledger reconciliation + goal_completion ledger pair run fire-and-forget
    # after the emit so the wire event is not blocked by ledger work.
    seeded_evidence = (plan_result.evidence_summary or "").strip()
    if not seeded_evidence and (final_output or "").strip():
        seeded_evidence = str(final_output).strip()[:2048]
    # Unified goal follow-on (ask producer): an ask-mode goal ends with its
    # answer delivered, so execution is always pending the operator's explicit
    # confirm. The handoff re-runs the original request in agent mode; the
    # daemon parks it (confirmation="user") and the client follow-up bar
    # decides. No prose sniffing — the operator is the decision authority.
    # origin_mode="ask" lets the client bar keep the plan-first ladder default.
    ask_follow_on: FollowOn | None = None
    goal_mode = str(graph_state.get("interaction_mode") or INTERACTION_MODE_AGENT)
    if goal_mode == INTERACTION_MODE_ASK:
        ask_prompt = resolve_user_request(state)
        if ask_prompt:
            ask_follow_on = mint_follow_on(ask_prompt, origin_mode=INTERACTION_MODE_ASK)
    updated_result = plan_result.model_copy(
        update={
            "full_output": final_output,
            "status": "done",
            "evidence_summary": seeded_evidence or plan_result.evidence_summary,
            # Unified goal follow-on: the continuation turn's mode is the
            # client's `as_mode` at confirm, so the handoff only carries the
            # producing mode (`origin_mode`). `ctx.scratch.follow_on` never
            # reaches here — plan approve short-circuits above.
            "follow_on": (_answered_follow_on(ctx, interaction_mode=goal_mode) or ask_follow_on),
        }
    )

    # Runner ``loop_assistant_messages_chunk`` replay: skip when synthesis already
    # streamed ``phase=goal_completion`` on ``messages`` (``stream_event``). Do not
    # skip for ``ledger_direct`` — headless CLI suppresses execute-phase prose
    # and relies on this replay for the user-visible answer (RFC-614 / RFC-500).
    skip_goal_completion_wire_duplicate = (
        action == CompletionStrategy.SYNTHESIZE and not used_synthesis_fallback
    )
    # Refresh the goal's token snapshot: record_progress takes it before the
    # goal-completion synthesis runs, so without this refresh the checkpoint
    # total permanently misses the synthesis call's tokens.
    try:
        await ctx.state_manager.update_goal_tokens(
            goal_record, total_tokens=state.total_tokens_used
        )
    except Exception:
        logger.warning("[goal_completion] goal token refresh failed", exc_info=True)
    await ctx.emit(
        "completed",
        {
            "result": updated_result,
            "step_results_count": len(pre_clear_step_results),
            "skip_goal_completion_wire_duplicate": skip_goal_completion_wire_duplicate,
            "total_tokens_used": state.total_tokens_used,
            "token_usage_source": state.token_usage_source(),
        },
    )

    # JIU-02: launch ledger reconciliation + goal_completion ledger pair as a
    # fire-and-forget background task so the ``completed`` wire event is not
    # blocked. The task is tracked on ``ctx.ledger_reconciliation_task`` and
    # drained by ``await_goal_completion_tail_persistence`` before close().
    ctx.ledger_reconciliation_task = asyncio.create_task(
        _ledger_reconciliation_background(
            final_output=final_output or "",
            state=state,
            iteration_completed=iteration_completed,
            action=action,
            context_engine=ctx.ce,
        ),
        name=f"goal-ledger-reconcile-{str(getattr(ctx.state_manager, 'loop_id', 'unknown'))[:12]}",
    )

    logger.info(
        "Goal completed: iterations=%d duration=%dms action=%s",
        state.iteration,
        state.total_duration_ms,
        action.value,
    )

    _start_goal_completion_tail_persistence(
        ctx,
        goal_record=goal_record,
    )
    # Force garbage collection after goal completion to reclaim
    # LLM streaming objects (langchain message buffers, tokenizer caches, etc.)
    # This prevents accumulation of ephemeral objects across multiple queries.
    gc.collect()
    out: dict[str, Any] = {"last_outcome": "completed"}
    return out
