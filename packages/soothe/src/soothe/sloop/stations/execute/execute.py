"""Execute planned steps via CoreAgent."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

from soothe.config.constants import DEFAULT_CLARIFICATION_HISTORY_CAP
from soothe.context.models import StepExecution
from soothe.events import STRANGE_LOOP_CONTEXT_COMPACTED
from soothe.events.catalog import CLARIFICATION_REQUESTED
from soothe.sloop.clarification.approval_options import (
    is_approve_answer,
    is_remember_answer,
)
from soothe.sloop.clarification.detector import ClarificationDetector
from soothe.sloop.clarification.directive_history import (
    append_history_entry,
    backfill_directive_ids,
    cap_history,
    is_real_answer,
    prior_answers_for_questions,
)
from soothe.sloop.clarification.dynamic_rules import remember_record
from soothe.sloop.clarification.origins import (
    ORIGIN_COVERAGE_GATE,
    ORIGIN_EXECUTE,
    ORIGIN_TOOL_APPROVAL,
)
from soothe.sloop.clarification.protocol import (
    ClarificationRequest,
    LoopStateView,
    answer_from_state,
    answer_to_state,
    request_from_state,
    request_to_state,
)
from soothe.sloop.clarification.tool_approval_pipeline import approval_record
from soothe.sloop.engine.execute.context_window_manager import ContextWindowManager
from soothe.sloop.engine.execute.executor import Executor, StepWaveQueued, StepWaveStart
from soothe.sloop.engine.execute.step_wave_types import (
    TOOL_BUDGET_EXHAUSTED,
    StepClarificationPause,
    StepCompletionReport,
    StepResumeRouting,
    StepRetryNotice,
)
from soothe.sloop.orchestrator.node_base import _maybe_await
from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
from soothe.sloop.relay.inbox import RelayInbox
from soothe.sloop.relay.outbox import build_clarification_resume_payload
from soothe.sloop.relay.reconcile import reconcile_inbox_with_checkpoints
from soothe.sloop.relay.relay import ConsumedAnswer
from soothe.sloop.relay.ticket import ResumeTicket
from soothe.sloop.state.schemas import (
    AgentDecision,
    LoopState,
    PlanResult,
    StepAction,
    StepExecutionRecord,
)
from soothe.sloop.utils.messages import LoopAIMessage, LoopHumanMessage
from soothe.sloop.utils.step_title import ROOT_STEP_TITLE, preview_step_title

logger = logging.getLogger(__name__)

_STREAM_CHUNK_LEN = 3
_RECENT_STEP_OUTPUTS_CAP = 8

PLANNER_ASK_INTERRUPT_PREFIX = "planner-ask:"
"""Sentinel prefix marking a clarification request that came from a planner-emitted
`kind="ask_user"` step rather than a real CoreAgent `ask_user` interrupt.
On answer arrival, `node_execute` synthesizes a `StepExecutionRecord` for the matching
step id instead of trying to resume a CoreAgent interrupt that never existed."""


def _build_loop_state_view(
    ctx: LoopRuntimeContext,
    *,
    allowlist: list[dict[str, Any]] | None = None,
) -> LoopStateView:
    state = ctx.loop_state
    goal_record = ctx.goal_record
    plan_result = ctx.scratch.plan_result
    recent: list[str] = []
    for sr in state.step_results[-_RECENT_STEP_OUTPUTS_CAP:]:
        try:
            recent.append(sr.to_evidence_string(truncate=True))
        except AttributeError:
            recent.append(str(getattr(sr, "output", "")))
    plan_summary: str | None = None
    if plan_result is not None:
        decision = getattr(plan_result, "decision", None)
        steps = getattr(decision, "steps", None) if decision else None
        if steps:
            plan_summary = "\n".join(f"{i}. {s.description}" for i, s in enumerate(steps, 1))
        if not plan_summary:
            plan_summary = getattr(plan_result, "next_action", None)
    # goal_user_submission holds the original user line (set by strange_loop.continue_goal).
    # Fall back to goal when goal_user_submission is None.
    from soothe.sloop.utils.goal_text import resolve_user_request

    user_request = resolve_user_request(state)

    # Build prior clarifications from the loop state's clarification history.
    prior_clarifications = _extract_prior_clarifications(state)

    return LoopStateView(
        goal_id=getattr(goal_record, "goal_id", "") or "",
        goal_description=user_request,
        user_request=user_request,
        iteration=getattr(state, "iteration", 0),
        intent_classification=getattr(state, "intent_classification", None),
        plan_summary=plan_summary,
        recent_step_outputs=tuple(recent),
        workspace_summary=getattr(state, "workspace", None),
        active_skills=tuple(getattr(state, "activated_skill_names", []) or []),
        active_mcp_servers=tuple(getattr(state, "active_mcp_servers", []) or []),
        prior_clarifications=prior_clarifications,
        tool_approval_allowlist=tuple(allowlist) if allowlist else (),
    )


def _resolved_clarification_mode(ctx: LoopRuntimeContext) -> str | None:
    """Derive the live clarification mode from the attached policy type.

    Propagated to the executor's configurable so
    `AutoModeMiddleware` can decide interrupt vs inline resolution. Returns
    `None` when no policy is attached (headless runs without clarification).
    """
    policy = getattr(ctx, "clarification_policy", None)
    if policy is None:
        return None
    from soothe.sloop.clarification.auto import AutoClarificationPolicy
    from soothe.sloop.clarification.interactive import InteractiveClarificationPolicy

    if isinstance(policy, InteractiveClarificationPolicy):
        return "manual"
    if isinstance(policy, AutoClarificationPolicy):
        return "auto"
    return None


def _maybe_record_gate_answer(
    chunk: Any,
    state: Any,
    state_dict: dict[str, Any] | None = None,
) -> bool:
    """Record an AskUserGate inline answer into clarification history.

    Returns True when the chunk is a `clarification_auto_answered` custom
    event (consumed here — not forwarded as a stream event). The entry shape
    matches `await_clarification`'s history append so later veritas calls
    see prior gate Q&A. Both writes are same-turn visibility: the in-memory
    state serves veritas and the shared `state_dict` snapshot serves the
    executor's re-ask guard within this wave. Durable history writes go
    through `await_clarification` (the graph-channel patch).
    """
    if not (isinstance(chunk, tuple) and len(chunk) == _STREAM_CHUNK_LEN):
        return False
    _ns, mode, data = chunk
    if mode != "custom" or not isinstance(data, dict):
        return False
    from soothe.events.catalog import CLARIFICATION_AUTO_ANSWERED

    if data.get("type") != CLARIFICATION_AUTO_ANSWERED:
        return False
    questions = data.get("questions")
    answers = data.get("answers")
    if not (isinstance(questions, list) and isinstance(answers, list) and answers):
        return False
    channel_history = (
        state_dict.get("clarification_history") if isinstance(state_dict, dict) else None
    )
    history = (
        list(channel_history)
        if channel_history is not None
        else list(getattr(state, "clarification_history", []) or [])
    )
    history = backfill_directive_ids(history)
    append_history_entry(
        history,
        questions=list(questions),
        answers=[str(a) for a in answers],
        source=str(data.get("source") or "veritas"),
        confidence=data.get("confidence"),
    )
    history = cap_history(history, DEFAULT_CLARIFICATION_HISTORY_CAP)
    try:
        state.clarification_history = list(history)
    except AttributeError:
        logger.debug("[execute] cannot record gate answer: loop state missing field")
    if isinstance(state_dict, dict):
        state_dict["clarification_history"] = list(history)
    logger.info(
        "[execute] recorded ask_user gate answer into clarification history (%d question(s))",
        len(questions),
    )
    return True


def _extract_prior_clarifications(state: Any) -> tuple[str, ...]:
    """Extract prior Q&A pairs from the loop state's clarification history.

    Reads from `state.clarification_history` when present (a list of dicts
    with `questions`, `answers`, `source`, and `confidence` keys).
    Returns an empty tuple when no history exists.
    """
    history = getattr(state, "clarification_history", None)
    if not history:
        return ()
    entries: list[str] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        questions = item.get("questions") or []
        answers = item.get("answers") or []
        source = item.get("source", "unknown")
        confidence = item.get("confidence")
        for i, q in enumerate(questions):
            a = answers[i] if i < len(answers) else "(no answer)"
            # Single source for "not a real answer" — retry/bypass entries and
            # sentinel spellings never reach veritas as prior Q&A (the
            # unfiltered replay could seed veritas with a retry sentinel).
            if not is_real_answer(str(source), str(a)):
                continue
            conf_str = f", conf={confidence:.2f}" if confidence is not None else ""
            entries.append(f"Q: {q}\nA: {a} (source={source}{conf_str})")
    return tuple(entries)


def _coverage_gate_already_answered(
    gate_questions: list[Any],
    history: Any,
) -> bool:
    """Check whether every gate question was already answered in history.

    Prevents the coverage-gate re-ask dead loop: when the eval LLM re-emits
    a ``pending_clarification`` whose question text matches a prior entry in
    ``clarification_history`` with a real answer (not the autopilot retry
    sentinel), the gate is skipped instead of re-queued to the relay. The
    eval envelope (``_eval_envelope``) includes the prior Q&A so the LLM
    can proceed to a coverage verdict or actionable subtasks instead of
    re-asking. The matching lives in `clarification.directive_history` and
    also backs the execute-origin re-ask guard.

    Returns ``True`` when ALL gate questions have a matching prior answer.
    """
    return prior_answers_for_questions(gate_questions, history) is not None


def _is_rate_limit_error(error: str | None) -> bool:
    """Check if an error message indicates a rate limit (429) failure."""
    if not error:
        return False
    lower = error.lower()
    return "429" in lower or "rate limit" in lower or "throttling" in lower


def _format_ask_user_questions(questions: tuple[str, ...]) -> str:
    if not questions:
        return "(no questions captured)"
    return "\n".join(f"{i}. {q}" for i, q in enumerate(questions, 1))


def _build_planner_ask_synth_result(
    step_id: str,
    *,
    answers: tuple[str, ...],
    source: str,
    questions: tuple[str, ...],
    confidence: float | None,
    thread_id: str,
) -> StepExecutionRecord:
    """Synthesize a successful StepExecutionRecord for a planner ask_user answer.

    Extracted from the two duplicated construction sites in ``node_execute``
    (the ``decision is None`` resume path and the Branch 1 continued path)
    so payload format changes apply in one place.
    """
    outcome_payload: dict[str, Any] = {
        "kind": "ask_user",
        "answers": list(answers),
        "source": source,
        "questions": list(questions),
    }
    if confidence is not None:
        outcome_payload["confidence"] = confidence
    return StepExecutionRecord(
        step_id=step_id,
        success=True,
        duration_ms=0,
        thread_id=thread_id,
        outcome=outcome_payload,
        tool_call_count=0,
    )


def _format_ask_user_answers(
    questions: tuple[str, ...],
    answers: tuple[str, ...],
    *,
    source: str,
    confidence: float | None,
) -> str:
    header = f"Answered (source={source or 'unknown'}"
    if confidence is not None:
        header += f", confidence={confidence:.2f}"
    header += "):"
    if not answers:
        return f"{header}\n(no answers captured)"
    pairs = []
    for idx, ans in enumerate(answers, 1):
        question = questions[idx - 1] if idx - 1 < len(questions) else ""
        if question:
            pairs.append(f"{idx}. Q: {question}\n   A: {ans}")
        else:
            pairs.append(f"{idx}. A: {ans}")
    return f"{header}\n" + "\n".join(pairs)


def _append_ask_user_loop_messages(
    state: LoopState,
    *,
    step_id: str,
    description: str,
    questions: tuple[str, ...],
    answers: tuple[str, ...],
    source: str,
    confidence: float | None,
    context_engine: Any | None = None,
) -> None:
    """Mirror the executor (Execute → AI) ledger pattern for ask_user steps.

    plan-assess / plan-generate consume `state.loop_messages` to ground the
    next planning iteration. Without this pair the loop re-asks the same
    clarification because it has no record of what was asked or answered.
    """
    from soothe.sloop.utils.ledger_compaction import compact_execute_human_content
    from soothe.sloop.utils.messages import _record_ledger_message

    questions_block = _format_ask_user_questions(questions)
    answers_block = _format_ask_user_answers(
        questions, answers, source=source, confidence=confidence
    )
    stub_step = StepAction(id=step_id, description=description, expected_output="User answers")
    human = LoopHumanMessage(
        content=compact_execute_human_content(stub_step) + f"\n\nQUESTIONS:\n{questions_block}",
        thread_id=state.thread_id,
        iteration=state.iteration,
        goal_summary=(state.goal[:200] if state.goal else None),
        workspace=state.workspace,
        phase="execute_step",
        step_id=step_id,
    )
    ai = LoopAIMessage(
        content=answers_block,
        thread_id=state.thread_id,
        iteration=state.iteration,
        phase="execute_step",
        step_id=step_id,
    )
    _record_ledger_message(context_engine, human, "execute_step")
    _record_ledger_message(context_engine, ai, "execute_step")


async def _record_and_emit_step_completed(
    ctx: LoopRuntimeContext,
    *,
    result: StepExecutionRecord,
    step_desc: dict[str, str],
) -> None:
    """Apply step outcome to loop state and emit `step_completed` for live UIs."""
    state = ctx.loop_state
    state.add_step_result(result)
    if state.working_memory is not None:
        outcome_summary = result.to_evidence_string(truncate=True)
        state.working_memory.record_step_result(
            step_id=result.step_id,
            description=step_desc.get(result.step_id, ""),
            output=outcome_summary,
            error=result.error,
            success=result.success,
        )
    if result.success:
        output_preview = "Done"
        if result.tool_call_count > 0:
            output_preview = f"Done [{result.tool_call_count} tools]"
    else:
        output_preview = f"Failed: {result.error[:50]}" if result.error else "Failed"

    payload: dict[str, Any] = {
        "step_id": result.step_id,
        "success": result.success,
        "output_preview": output_preview,
        "error": result.error or None,
        "duration_ms": result.duration_ms,
        "tool_call_count": result.tool_call_count,
        "subgraph_tool_call_count": result.subgraph_tool_call_count,
        "total_tokens_used": state.total_tokens_used,
        "token_usage_source": state.token_usage_source(),
        "context_percentage_consumed": float(result.context_percentage_consumed or 0.0),
        "retry_attempt": result.retry_attempt,
        "recovered_by_retry": result.recovered_by_retry,
        "prior_attempts_tool_calls": result.prior_attempts_tool_calls,
        "prior_attempts_duration_ms": result.prior_attempts_duration_ms,
    }
    # Diagnostic reason code: `tool_budget_exhausted` when the per-step tool
    # call budget cut the stream short. Consumed by the display layer to render
    # the dedicated budget-exhausted badge instead of the truncated artifact.
    if result.hit_tool_budget:
        payload["reason"] = TOOL_BUDGET_EXHAUSTED
    # Surface ask_user Q&A on the event so the TUI can render the resolved
    # question/answer pair on the step card.
    if isinstance(result.outcome, dict) and result.outcome.get("kind") == "ask_user":
        clarification: dict[str, Any] = {
            "questions": list(result.outcome.get("questions") or ()),
            "answers": list(result.outcome.get("answers") or ()),
            "source": str(result.outcome.get("source") or ""),
        }
        confidence = result.outcome.get("confidence")
        if confidence is not None:
            clarification["confidence"] = float(confidence)
        payload["clarification"] = clarification

    await ctx.emit("step_completed", payload)


async def _ensure_ce_step_for_resume(
    ctx: LoopRuntimeContext,
    step_id: str,
    *,
    description: str,
) -> None:
    """Create the CE root step for a resume synth when the DAG lost it."""
    if ctx.ce is None or not ctx.ce_goal_id:
        return
    try:
        goal = await ctx.ce.get_goal(ctx.ce_goal_id)
        if goal is None or step_id in goal.steps.nodes:
            return
        from soothe.context.models import StepNode

        node = StepNode(
            id=step_id,
            description=preview_step_title(description),
            full_description=description,
            status="pending",
            parent_step_id=None,
            plan_iteration=0,
        )
        await ctx.ce.add_step(ctx.ce_goal_id, node)
        await ctx.ce.activate_step(ctx.ce_goal_id, step_id)
        logger.info("[execute] resume synth: CE step %s was missing; recreated", step_id)
    except Exception:
        logger.warning(
            "[execute] resume synth: failed to ensure CE step %s", step_id, exc_info=True
        )


async def _persist_planner_ask_step_outcome(
    ctx: LoopRuntimeContext,
    result: StepExecutionRecord,
) -> None:
    """Record a synthesized planner `ask_user` step into the plan DAG and CE.

    `LoopState.add_step_result` is a no-op when CE is bound; without explicit
    persistence here, Branch 2 would re-detect the same ready `ask_user` step
    and loop forever through `await_clarification`.
    """
    try:
        ctx.plan_manager.record_step_outcomes([result])
    except Exception:
        logger.exception(
            "[execute] plan_manager.record_step_outcomes failed for planner ask step %s",
            result.step_id,
        )

    if ctx.ce is None or not ctx.ce_goal_id:
        return

    try:
        from soothe.context.models import StepExecution

        execution = StepExecution(
            duration_ms=result.duration_ms,
            thread_id=result.thread_id,
            error=result.error,
            error_type=result.error_type,
            outcome=result.outcome if result.outcome else None,
            tool_call_count=result.tool_call_count,
            subagent_task_completions=result.subagent_task_completions,
            hit_subagent_cap=result.hit_subagent_cap,
            hit_tool_budget=result.hit_tool_budget,
            retry_attempt=result.retry_attempt,
            recovered_by_retry=result.recovered_by_retry,
            prior_attempts_tool_calls=result.prior_attempts_tool_calls,
            prior_attempts_duration_ms=result.prior_attempts_duration_ms,
        )
        if result.success:
            await ctx.ce.complete_step(ctx.ce_goal_id, result.step_id, execution)
        else:
            await ctx.ce.fail_step(ctx.ce_goal_id, result.step_id, execution)
        ctx.ce.defer_save()
        # RFC-SLP-005: terminal event after the CE status flip.
        from soothe.sloop.pce.events import emit_pce_event

        emit_pce_event(
            ctx.state_manager.loop_id,
            "step_completed" if result.success else "step_failed",
            goal_id=ctx.ce_goal_id,
            step_id=result.step_id,
        )
    except Exception:
        logger.warning(
            "[execute] CE step feedback failed for planner ask step %s",
            result.step_id,
            exc_info=True,
        )


async def _persist_wave_outcomes_on_park(
    ctx: LoopRuntimeContext,
    step_results: list[StepExecutionRecord],
    *,
    paused_step_ids: set[str],
    decompose_parent_ids: set[str],
) -> None:
    """Persist non-paused step outcomes to the plan DAG and CE when a wave parks.

    When EXECUTE captures a clarification mid-wave, `route_after_execute`
    routes to `await_clarification` — skipping `record_iteration`, the
    station that normally writes step outcomes to CE. Without this hook the
    finished siblings stay `active` in CE, so the resumed wave re-dispatches
    them from scratch (fresh LLM streams, refilled tool budgets) because
    `get_ready_steps` cannot see their outcomes.

    Mirrors `node_record_iteration`'s CE feedback (complete_step / fail_step
    + close_report + PCE events + explicit save) minus the iteration bookkeeping
    that belongs to a finished wave. The explicit `save()` matters because
    `await_user` skips its own save on resume turns.

    Skipped ids:
        * `paused_step_ids` — the interrupted step must stay `active` so
          the resume path re-enters its ticket thread.
        * `decompose_parent_ids` — RECONCILE owns their `decomposed`
          transition; completing them here would corrupt the handoff.

    Args:
        ctx: Loop runtime context (CE + goal id read from it).
        step_results: Records from the parked wave (paused steps are absent —
            the executor yields `StepClarificationPause` for those).
        paused_step_ids: Step ids parked behind a clarification ticket.
        decompose_parent_ids: Step ids that queued decomposition proposals.

    Returns:
        None. Failures are logged and swallowed — a persistence error must
        not strand the clarification queue.
    """
    skipped = paused_step_ids | decompose_parent_ids
    persistable = [r for r in step_results if r.step_id not in skipped]
    # IG-843: an eval parent parked in this wave still gets its verdict-bearing
    # execution attached (no status flip — RECONCILE owns `decomposed`).
    for r in step_results:
        if r.step_id in decompose_parent_ids:
            from soothe.sloop.stations.execute.record_progress import (
                attach_decompose_parent_execution,
            )

            await attach_decompose_parent_execution(ctx.ce, ctx.ce_goal_id, r)
    if not persistable:
        return

    try:
        ctx.plan_manager.record_step_outcomes(persistable)
    except Exception:
        logger.exception(
            "[execute] plan_manager.record_step_outcomes failed on park (%d records)",
            len(persistable),
        )

    if ctx.ce is None or not ctx.ce_goal_id:
        return

    try:
        from soothe.context.models import StepCloseReport
        from soothe.context.planning_step_planner import step_execution_from_record

        for r in persistable:
            execution = step_execution_from_record(r)
            if isinstance(r.outcome, dict):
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
            # RFC-SLP-005: terminal events fire after the CE status flip.
            _emit_pce(
                ctx,
                "step_completed" if r.success else "step_failed",
                step_id=r.step_id,
                tool_count=getattr(r, "tool_call_count", None),
                duration_ms=getattr(r, "duration_ms", None),
            )
        await ctx.ce.save()
        logger.info(
            "[execute] parked wave: persisted %d step outcome(s) to CE (paused=%d, decompose=%d)",
            len(persistable),
            len(paused_step_ids),
            len(decompose_parent_ids),
        )
    except Exception:
        logger.warning("[execute] CE step feedback failed on park", exc_info=True)


# IG-843: pause-segment snapshots kept per step (bounded ring).
_MAX_PAUSE_EXECUTIONS = 4
# Outcome keys dropped from a pause snapshot: the full step envelope and the
# long prior-AI tail stay in the ledger; the snapshot feeds only the compact
# cross-segment work evidence for the close assessment.
_PAUSE_OUTCOME_DROP_KEYS = ("step_input", "prior_ai_output")


def _pause_snapshot_execution(record: StepExecutionRecord) -> StepExecution:
    """Build the compact `StepExecution` snapshot for a paused segment.

    A pause is progress, not a failure — the snapshot's segment-local
    `duration_ms` carries the paused segment's active work, and any tool
    error from the interrupted segment stays in the outcome's
    recoverable-error list, never on the persisted `error` field. Consumers
    that need failure state must check `paused` rather than `error`.
    """
    outcome = dict(record.outcome or {})
    for key in _PAUSE_OUTCOME_DROP_KEYS:
        outcome.pop(key, None)
    return StepExecution(
        duration_ms=record.duration_ms,
        thread_id=record.thread_id,
        error=None,
        error_type=None,
        paused=True,
        outcome=outcome or None,
        tool_call_count=record.tool_call_count,
        subagent_task_completions=record.subagent_task_completions,
        hit_subagent_cap=record.hit_subagent_cap,
        hit_tool_budget=record.hit_tool_budget,
        hit_identical_repeat=record.hit_identical_repeat,
    )


async def _persist_pause_snapshot(
    ctx: LoopRuntimeContext,
    pause: StepClarificationPause,
) -> None:
    """Persist the paused segment's execution onto the StepNode.

    The resumed dispatch collects these snapshots so the close assessment
    weighs the accumulated work instead of only the resumed segment's answer
    echo. Best-effort: a persistence error must not strand the pause.
    """
    record = pause.paused_result
    if record is None:
        return
    ce = ctx.ce
    goal_id = ctx.ce_goal_id
    if ce is None or not goal_id:
        return
    try:
        goal = await _maybe_await(ce.get_goal(goal_id))
        if goal is None:
            return
        node = goal.steps.nodes.get(pause.step_id)
        if node is None:
            return
        node.pause_executions.append(_pause_snapshot_execution(record))
        if len(node.pause_executions) > _MAX_PAUSE_EXECUTIONS:
            del node.pause_executions[:-_MAX_PAUSE_EXECUTIONS]
        ce.defer_save()
        logger.info(
            "[execute] persisted pause-segment snapshot for step %s "
            "(paused tools=%d, snapshots=%d)",
            pause.step_id,
            record.tool_call_count,
            len(node.pause_executions),
        )
    except Exception:
        logger.warning(
            "[execute] pause-segment snapshot persist failed (step=%s)",
            pause.step_id,
            exc_info=True,
        )


async def _collect_pause_executions(ctx: LoopRuntimeContext) -> dict[str, list[StepExecution]]:
    """Snapshot per-step pause executions from the CE StepDAG for the Executor.

    Read once per execute wave: pauses land on prior dispatches, so the
    construction-time view is complete for the close assessments this wave
    will run.
    """
    ce = ctx.ce
    goal_id = ctx.ce_goal_id
    if ce is None or not goal_id:
        return {}
    try:
        goal = await _maybe_await(ce.get_goal(goal_id))
    except Exception:
        logger.warning("[execute] pause-execution collection failed", exc_info=True)
        return {}
    if goal is None:
        return {}
    return {
        sid: list(node.pause_executions)
        for sid, node in goal.steps.nodes.items()
        if node.pause_executions
    }


async def _record_ce_step_progress(
    ctx: LoopRuntimeContext,
    step_id: str,
    *,
    kind: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """Project a fine-grained step status change into CE (best-effort)."""
    ce = ctx.ce
    goal_id = ctx.ce_goal_id
    if ce is None or not goal_id:
        return
    try:
        await ce.record_step_progress(goal_id, step_id, kind=kind, detail=detail)
    except Exception:
        logger.warning(
            "[execute] CE step progress failed (kind=%s step=%s)", kind, step_id, exc_info=True
        )


def _emit_pce(ctx: LoopRuntimeContext, kind: str, **payload: Any) -> None:
    """Fire-and-forget PCE event; emit_pce_event never raises."""
    from soothe.sloop.pce.events import emit_pce_event

    emit_pce_event(
        ctx.state_manager.loop_id,
        kind,
        goal_id=ctx.ce_goal_id,
        **payload,
    )


async def node_execute(ctx: LoopRuntimeContext, state_dict: dict[str, Any]) -> dict[str, Any]:
    """Run ready steps, stream events, apply step results to `LoopState`."""
    strange_loop = ctx.strange_loop
    state = ctx.loop_state
    state_manager = ctx.state_manager
    goal_record = ctx.goal_record
    checkpoint = ctx.checkpoint
    decision = ctx.scratch.decision
    plan_result = ctx.scratch.plan_result

    # Hydrate the relay from the relay_state channel so a fresh ainvoke
    # reconstructs the inbox + scratch (decision/plan_result/resume_ticket)
    # from the checkpoint before the resume path reads them.
    # Pass the current goal_id so stale entries from a cancelled prior goal
    # are filtered out during hydration (cancel → resubmit bug fix).
    if ctx.scratch.iteration_perf_start is None:
        ctx.scratch.iteration_perf_start = time.perf_counter()
    relay = getattr(ctx, "relay", None)
    relay_state_in = state_dict.get("relay_state")
    if relay is not None and isinstance(relay_state_in, dict):
        _current_goal_id = getattr(goal_record, "goal_id", None)
        relay.hydrate_from_channels(
            relay_state_in,
            scratch=ctx.scratch,
            current_goal_id=_current_goal_id,
        )
        if ctx.scratch.decision is not None and decision is None:
            decision = ctx.scratch.decision
        if ctx.scratch.plan_result is not None and plan_result is None:
            plan_result = ctx.scratch.plan_result
        # The CoreAgent checkpoint is the source of truth for pending
        # interrupts; drop inbox entries whose interrupt no longer exists on
        # their fork thread (stale after worker crash / resolved elsewhere).
        if any(entry.resume_ticket.thread_id for entry in relay.inbox):
            from soothe.coreagent.lazy import LazyCoreAgent

            core_agent = strange_loop.core_agent
            if isinstance(core_agent, LazyCoreAgent):
                await core_agent.amaterialize()
            await reconcile_inbox_with_checkpoints(
                core_agent,
                relay.inbox,
                loop_id=state_manager.loop_id,
                emit=ctx.emit,
            )

    ready_n = len(decision.steps) if decision is not None else 0
    logger.info(
        "[execute] start loop_id=%s iteration=%s ready_steps=%d",
        state_manager.loop_id,
        state.iteration,
        ready_n,
    )

    # RFC-622: consume any answer left by a prior await_clarification visit.
    resume_answer_payload: dict[str, Any] | None = None
    planner_ask_answered_step_id: str | None = None
    planner_ask_answers: tuple[str, ...] = ()
    planner_ask_source: str = ""
    planner_ask_questions: tuple[str, ...] = ()
    planner_ask_confidence: float | None = None
    # IG-774: loop-scoped tool-approval allowlist. Materialized from graph
    # state, mutated on a human approval, threaded into the live view (so the
    # next capture already reflects it) and written back when dirty. The dirty
    # gate keeps a non-approving turn from wiping the persisted channel.
    current_allowlist: list[dict[str, Any]] = list(state_dict.get("tool_approval_allowlist") or [])
    allowlist_dirty = False
    pending_answer_states: list[dict[str, Any]] = []
    pending_request_states: list[dict[str, Any]] = []
    consumed_tickets: list[ResumeTicket] = []
    consumed_ticket: ResumeTicket | None = None
    consumed_batch: list[ConsumedAnswer] | None = None
    # The relay owns the answer records; consume the batch (pops the head plus
    # its answered same-thread prefix, reading the answers projected by
    # await_user). The full entries travel — a rollback re-enqueues them
    # byte-for-byte.
    if relay is not None and isinstance(relay_state_in, dict):
        consumed_batch = relay.consume_answer_batch(relay_state_in)
        if consumed_batch:
            for consumed_answer in consumed_batch:
                pending_request_states.append(request_to_state(consumed_answer.request))
                pending_answer_states.append(answer_to_state(consumed_answer.answer))
                consumed_tickets.append(consumed_answer.resume_ticket)
            consumed_ticket = consumed_tickets[0]
    if pending_answer_states and pending_request_states:
        try:
            first_ans = answer_from_state(pending_answer_states[0])
            origin_iid = str(pending_request_states[0].get("origin_interrupt_id", ""))
            if origin_iid.startswith(PLANNER_ASK_INTERRUPT_PREFIX):
                # Branch 1: planner-emitted ask_user step. No CoreAgent
                # interrupt to resume — instead synthesize a StepExecutionRecord below
                # so the next get_ready_steps() call naturally skips this step.
                planner_ask_answered_step_id = origin_iid[len(PLANNER_ASK_INTERRUPT_PREFIX) :]
                planner_ask_answers = tuple(first_ans.answers)
                planner_ask_source = first_ans.source
                planner_ask_questions = tuple(
                    str(q) for q in (pending_request_states[0].get("questions") or ())
                )
                planner_ask_confidence = first_ans.confidence
            elif origin_iid:
                # Branch 2/3 unified: tool_approval maps the relay's answer to a
                # HITL ``decisions`` payload; ask_user (execute) delivers the
                # answers verbatim so the tool returns the Q&A and the agent
                # continues its turn on the original step thread (IG-763).
                # Same-thread entries merge into ONE id-keyed resume map — a
                # single Command(resume=...) resolves every pending interrupt
                # of the head's fork thread (batch resume).
                resume_answer_payload = {}
                for req_state, ans_state, entry_ticket in zip(
                    pending_request_states, pending_answer_states, consumed_tickets
                ):
                    req = request_from_state(req_state)
                    ans = answer_from_state(ans_state)
                    resume_answer_payload.update(build_clarification_resume_payload(req, ans))
                    origin_node = str(req_state.get("origin_node", ""))
                    # IG-774 / IG-797: record a human tool_approval
                    # approval so the agent's retry of the same action
                    # auto-approves instead of re-escalating. One record per
                    # (action_request, answer) pair — only tools whose own
                    # answer is approve-family mint a grant (a batched
                    # [approve, reject] must not grant the rejected tool).
                    # Remember tokens ("Approve & remember") mint the
                    # generalized record (command prefix / parent directory)
                    # so the same class of action never re-asks in this loop.
                    if (
                        origin_node == ORIGIN_TOOL_APPROVAL
                        and ans.source == "human"
                        and ans.answers
                        and is_approve_answer(str(ans.answers[0]))
                    ):
                        req_metadata = req_state.get("metadata") or {}
                        if isinstance(req_metadata, dict):
                            action_requests = [
                                ar
                                for ar in (req_metadata.get("action_requests") or [])
                                if isinstance(ar, dict)
                            ]
                            for ar, answer in zip(
                                action_requests,
                                list(ans.answers) + [str(ans.answers[0])],
                            ):
                                if not is_approve_answer(str(answer)):
                                    continue
                                ar_args = ar.get("args") or {}
                                if is_remember_answer(str(answer)):
                                    rec = remember_record(
                                        str(ar.get("name") or ""), ar_args
                                    ) or approval_record(str(ar.get("name") or ""), ar_args)
                                else:
                                    rec = approval_record(str(ar.get("name") or ""), ar_args)
                                if rec is not None and rec not in current_allowlist:
                                    current_allowlist.append(rec)
                                    allowlist_dirty = True
                                    logger.info(
                                        "[execute] recorded loop allowlist %s "
                                        "tool=%s for tool_approval approval",
                                        "prefix/dir grant"
                                        if is_remember_answer(str(answer))
                                        else "signature",
                                        rec.get("tool"),
                                    )
                        # Record a rule-level override when the human approved a
                        # safety-escalated action so the same rule does not
                        # re-escalate for a different command in this loop.
                        escalated_rule = (
                            ans.audit.get("escalated_rule_id")
                            if isinstance(ans.audit, dict)
                            else None
                        )
                        if escalated_rule:
                            rule_rec = {"rule": escalated_rule}
                            if rule_rec not in current_allowlist:
                                current_allowlist.append(rule_rec)
                                allowlist_dirty = True
                                logger.info(
                                    "[execute] recorded loop allowlist rule override "
                                    "rule=%s for tool_approval approval",
                                    escalated_rule,
                                )
                    if origin_node != ORIGIN_TOOL_APPROVAL:
                        _append_ask_user_loop_messages(
                            state,
                            step_id=(entry_ticket.step_id if entry_ticket else None)
                            or "ask_user_resume",
                            description="Ask user clarifying question",
                            questions=tuple(str(q) for q in (req_state.get("questions") or ())),
                            answers=tuple(ans.answers),
                            source=ans.source,
                            confidence=ans.confidence,
                            context_engine=ctx.ce,
                        )
        except (ValueError, TypeError):
            logger.exception("[execute] malformed pending_clarification_answer; rolling back")
            if relay is not None and consumed_batch:
                relay.rollback_consume(consumed_batch)
                consumed_batch = None
                pending_answer_states.clear()
                pending_request_states.clear()
                consumed_tickets.clear()
                consumed_ticket = None

    # Clarification resume: sync the consumed ticket and hydrated decision onto
    # the live LoopState unconditionally — `_select_thread_for_step` reads both
    # from `state`, and the rebuild branch below only runs when the hydrated
    # decision was lost. Skipping the sync sent `Command(resume=...)` to a fresh
    # thread with no pending interrupt (empty step run marked failed).
    if resume_answer_payload is not None:
        if consumed_ticket is not None:
            state.resume_ticket = consumed_ticket
        if decision is not None and state.current_decision is None:
            state.current_decision = decision

    # IG-846: the resume payload belongs to the consumed ticket's owner step;
    # steps whose own ticket is still unanswered stay out of this wave so a
    # re-dispatch cannot stack a duplicate interrupt behind the pending one.
    # One routing object carries the contract into the executor.
    resume_owner_step_id = consumed_ticket.step_id if consumed_ticket is not None else None
    blocked_step_ids: frozenset[str] = (
        relay.inbox.pending_step_ids(exclude=resume_owner_step_id)
        if relay is not None
        else frozenset()
    )
    resume_routing = StepResumeRouting(
        owner_step_id=resume_owner_step_id if resume_answer_payload is not None else None,
        payload=resume_answer_payload,
        blocked_step_ids=frozenset(blocked_step_ids),
    )
    if (
        resume_answer_payload is not None
        and resume_owner_step_id
        and decision is not None
        and decision.steps
        and resume_owner_step_id not in {s.id for s in decision.steps}
    ):
        logger.warning(
            "[execute] resume ticket owner %s is absent from the resume wave "
            "steps; the rebuild path will synthesize its root step",
            resume_owner_step_id,
        )

    # The relay inbox owns the FIFO; consume_answer already dequeued the head.

    if decision is None or plan_result is None:
        # Resume path: ``ctx.scratch`` is freshly initialized for the new
        # ainvoke so the prior decision is gone.  Rebuild a minimal decision
        # from the captured step identity so the Executor can resume the
        # CoreAgent on the original thread via ``Command(resume=...)``.
        if resume_answer_payload is not None:
            # The relay owns the resume ticket (carried via consume_answer).
            # Sync it onto the live LoopState so ``_select_thread_for_step``
            # can reuse the interrupted thread for ``Command(resume=...)``.
            resume_ticket = consumed_ticket
            resume_tid = resume_ticket.thread_id if resume_ticket else None
            if resume_tid:
                resume_sid = resume_ticket.step_id if resume_ticket else None
                resume_desc = resume_ticket.step_description if resume_ticket else None
                root_step: StepAction | None = None
                if resume_sid:
                    goal_text = state.goal or "ask_user resume"
                    desc = (resume_desc or goal_text)[:80]
                    full_desc = resume_desc or goal_text
                    root_step = StepAction(
                        id=resume_sid,
                        description=desc,
                        full_description=full_desc,
                        is_dag_root=True,
                    )
                    logger.info(
                        "[execute] ask_user resume: rebuilt step %s from captured identity, "
                        "thread %s",
                        resume_sid,
                        resume_tid[:24],
                    )
                else:
                    # Planner-emitted ask_user: no captured step id — rebuild from CE.
                    if ctx.ce is not None and ctx.ce_goal_id:
                        goal = await _maybe_await(ctx.ce.get_goal(ctx.ce_goal_id))
                        if goal is not None:
                            root_node = next(
                                (
                                    n
                                    for n in goal.steps.nodes.values()
                                    if n.parent_step_id is None
                                    and n.status in ("active", "completed", "pending")
                                ),
                                None,
                            )
                            if root_node is not None:
                                from soothe.sloop.stations.decompose.dispatch import (
                                    _step_action_from_node,
                                )

                                root_step = _step_action_from_node(root_node)
                    if root_step is None:
                        # CE lost the step — create a synthetic root.
                        goal_text = state.goal or "ask_user resume"
                        root_step = StepAction(
                            id="ask_user_resume",
                            description=ROOT_STEP_TITLE,
                            full_description=goal_text,
                            is_dag_root=True,
                        )
                        if ctx.ce is not None and ctx.ce_goal_id:
                            from soothe.context.models import StepNode

                            root_node = StepNode(
                                id="ask_user_resume",
                                description=ROOT_STEP_TITLE,
                                full_description=goal_text,
                                status="pending",
                                parent_step_id=None,
                                plan_iteration=0,
                            )
                            await _maybe_await(ctx.ce.add_step(ctx.ce_goal_id, root_node))
                            await _maybe_await(
                                ctx.ce.activate_step(ctx.ce_goal_id, "ask_user_resume")
                            )
                        logger.info(
                            "[execute] ask_user resume: CE step lost, "
                            "created root step in CE, thread %s",
                            resume_tid[:24],
                        )
                decision = AgentDecision(
                    type="execute_steps",
                    execution_mode="parallel",
                    reasoning="ask_user interrupt resume",
                    steps=[root_step],
                )
                plan_result = PlanResult(
                    status="continue",
                    goal_progress="none",
                    assessment_reasoning="",
                    plan_action="keep",
                    require_goal_completion=False,
                    terminal_after_execute=False,
                    decision=decision,
                    next_action=root_step.description[:300],
                )
                ctx.scratch.decision = decision
                ctx.scratch.plan_result = plan_result
                state.current_decision = decision
                logger.info(
                    "[execute] ask_user resume: rebuilt decision (step %s), resuming on thread %s",
                    root_step.id,
                    resume_tid[:24],
                )
                # Decision rebuilt — jump past the `decision is None` block
                # to the normal Executor path below.
            else:
                logger.warning("[execute] ask_user resume: no resume_ticket on state")
        elif planner_ask_answered_step_id is not None:
            synth_result = _build_planner_ask_synth_result(
                planner_ask_answered_step_id,
                answers=planner_ask_answers,
                source=planner_ask_source,
                questions=planner_ask_questions,
                confidence=planner_ask_confidence,
                thread_id=state.thread_id,
            )
            ask_description = "Ask user clarifying question"
            step_desc_local = {planner_ask_answered_step_id: ask_description}
            _append_ask_user_loop_messages(
                state,
                step_id=planner_ask_answered_step_id,
                description=ask_description,
                questions=planner_ask_questions,
                answers=planner_ask_answers,
                source=planner_ask_source,
                confidence=planner_ask_confidence,
                context_engine=ctx.ce,
            )
            await _record_and_emit_step_completed(
                ctx, result=synth_result, step_desc=step_desc_local
            )
            # Recreate the CE step when the parked checkpoint predates the
            # park-time CE save (stale DAG with empty nodes): record_iteration
            # completes this id, and a missing node makes that a no-op —
            # root_eval then fatals on a not-green action tree. Mirrors the
            # Branch 1 CE-step-loss fallback below.
            await _ensure_ce_step_for_resume(
                ctx, planner_ask_answered_step_id, description=ask_description
            )
            # Synthesize a minimal decision/plan_result so node_record_iteration
            # runs its normal path (plan-DAG recording, CE persistence, iteration
            # advance) instead of fatally erroring on empty scratch. Mirrors the
            # resume-rebuild above (IG-762).
            root_step = StepAction(
                id=planner_ask_answered_step_id,
                description=ask_description,
                full_description=ask_description,
                is_dag_root=True,
            )
            decision = AgentDecision(
                type="execute_steps",
                execution_mode="parallel",
                reasoning="ask_user answer resume",
                steps=[root_step],
            )
            plan_result = PlanResult(
                status="continue",
                goal_progress="none",
                assessment_reasoning="",
                plan_action="keep",
                require_goal_completion=False,
                terminal_after_execute=False,
                decision=decision,
                next_action=ask_description[:300],
            )
            ctx.scratch.decision = decision
            ctx.scratch.plan_result = plan_result
            ctx.scratch.step_results = list(ctx.scratch.step_results or []) + [synth_result]
            state.current_decision = decision
            logger.info(
                "[execute] resumed clarification answer (no scratch decision); "
                "synthesized step_completed for %s, routing through record_iteration",
                planner_ask_answered_step_id,
            )
            return {"relay_state": {}} if relay is not None else {}
        else:
            logger.error("[execute] missing decision or plan_result on scratch")
            await ctx.emit(
                "fatal_error",
                {"error": "Execute without decision", "step_id": ""},
            )
            # Terminal fatal: scratch is unusable, so record_iteration would
            # fatal on the same condition and the graph would cascade
            # (record → reconcile → root_eval → finalize, each emitting its
            # own fatal_error). Mark the route so `route_after_execute`
            # terminalizes into FINALIZE directly. Step-level fatals (the
            # other exit below) keep the record → reconcile recovery flow.
            return {"last_outcome": "fatal", "execute_route": "finalize"}

    started_step_ids: set[str] = set()
    queued_step_ids: set[str] = set()

    async def _emit_step_queued_for_steps(steps: list[StepAction]) -> None:
        """Emit `step_queued` for ready steps waiting on `max_parallel_steps`."""
        for step in steps:
            if step.id in queued_step_ids or step.id in started_step_ids:
                continue
            queued_step_ids.add(step.id)
            await ctx.emit(
                "step_queued",
                {"step_id": step.id, "description": step.description},
            )

    async def _emit_step_started_for_steps(steps: list[StepAction]) -> None:
        """Emit `step_started` when a step enters an active execute batch (live TUI)."""
        for step in steps:
            if step.id in started_step_ids:
                continue
            started_step_ids.add(step.id)
            queued_step_ids.discard(step.id)
            await ctx.emit(
                "step_started",
                {
                    "step_id": step.id,
                    "description": step.description,
                },
            )

    step_results: list[StepExecutionRecord] = []
    # IG-846: steps this wave parked on a clarification (single source: the
    # executor's `StepClarificationPause` events, never an inbox-head scan).
    wave_paused_step_ids: set[str] = set()
    step_desc = {s.id: s.description for s in decision.steps}

    # Branch 1 continued: synthesize a successful StepExecutionRecord for the
    # planner-emitted ask_user step that was just answered. Recording it here
    # adds the id to state.completed_step_ids so the executor's
    # get_ready_steps() will skip it on the resumed wave.
    if planner_ask_answered_step_id is not None:
        ask_step = next(
            (s for s in decision.steps if s.id == planner_ask_answered_step_id),
            None,
        )
        synth_result = _build_planner_ask_synth_result(
            planner_ask_answered_step_id,
            answers=planner_ask_answers,
            source=planner_ask_source,
            questions=planner_ask_questions,
            confidence=planner_ask_confidence,
            thread_id=state.thread_id,
        )
        # Make the description available for the step_completed event even when
        # the answered step is not in decision.steps anymore.
        ask_description = (
            ask_step.description if ask_step is not None else "Ask user clarifying question"
        )
        step_desc.setdefault(planner_ask_answered_step_id, ask_description)
        step_results.append(synth_result)
        # Append the Q&A pair to the loop ledger so plan-assess and plan-generate
        # see the questions and resolved answers on the next iteration. Without
        # this the planner re-asks the same questions because the ledger only
        # carries executor-emitted (Execute → AI) pairs.
        _append_ask_user_loop_messages(
            state,
            step_id=planner_ask_answered_step_id,
            description=ask_description,
            questions=planner_ask_questions,
            answers=planner_ask_answers,
            source=planner_ask_source,
            confidence=planner_ask_confidence,
            context_engine=ctx.ce,
        )
        await _record_and_emit_step_completed(ctx, result=synth_result, step_desc=step_desc)
        await _persist_planner_ask_step_outcome(ctx, synth_result)

    # RFC-223: Pass checkpointer for thread fork inheritance
    checkpointer = strange_loop.core_agent.checkpointer

    # Branch 2: when the planner emits a kind="ask_user" step in this
    # wave, surface it to the clarification relay BEFORE running the executor.
    # The planner prompt limits this to one ask_user per wave, paired with no
    # other steps; we honor that by short-circuiting on the first such ready
    # step. Other ready steps will run on the resumed wave once the answer
    # arrives.
    if (
        ctx.clarification_policy is not None
        and planner_ask_answered_step_id is None
        and resume_answer_payload is None
    ):
        ready_steps = decision.get_ready_steps(state.dependency_completion_ids())
        ask_step = next((s for s in ready_steps if s.kind == "ask_user"), None)
        if ask_step is not None and ask_step.questions:
            ask_view = _build_loop_state_view(ctx, allowlist=current_allowlist)
            ask_iid = f"{PLANNER_ASK_INTERRUPT_PREFIX}{ask_step.id}"
            ask_request = ClarificationRequest(
                questions=tuple(ask_step.questions),
                origin_node=ORIGIN_EXECUTE,
                origin_interrupt_id=ask_iid,
                loop_state=ask_view,
            )
            logger.info(
                "[execute] planner-emitted ask_user step %s → routing to await_clarification (questions=%d)",
                ask_step.id,
                len(ask_step.questions),
            )
            # Emit step_started so live UIs surface the pending question;
            # _record_and_emit_step_completed will fire when the answer lands.
            await _emit_step_started_for_steps([ask_step])
            await ctx.emit(
                CLARIFICATION_REQUESTED,
                {
                    "questions": list(ask_step.questions),
                    "origin_node": ORIGIN_EXECUTE,
                    "mode": "manual",
                    "step_id": ask_step.id,
                },
            )
            if relay is not None:
                relay.inbox.enqueue(
                    ask_request,
                    resume_ticket=ResumeTicket(),
                    step_id=ask_step.id,
                    goal_id=getattr(goal_record, "goal_id", None),
                )
                return relay.project_to_channels(scratch=ctx.scratch, mark_parked_head=True)
            return {}

    clarification_capture = relay.inbox if relay is not None else RelayInbox()
    clarification_detector: ClarificationDetector | None = None
    clarification_view: LoopStateView | None = None
    if ctx.clarification_policy is not None:
        clarification_detector = ClarificationDetector()
        clarification_view = _build_loop_state_view(ctx, allowlist=current_allowlist)
    from soothe.coreagent.lazy import LazyCoreAgent

    if isinstance(strange_loop.core_agent, LazyCoreAgent):
        await strange_loop.core_agent.amaterialize()

    from soothe.sloop.engine.execute.step_brief_hydrator import StepBriefHydrator

    hydrator_model = strange_loop._fast_llm or strange_loop.goal_synthesis_model()
    step_brief_hydrator = (
        StepBriefHydrator(hydrator_model, strange_loop.config) if hydrator_model else None
    )

    run_executor = Executor(
        strange_loop.core_agent,
        checkpointer=checkpointer,
        max_parallel_steps=strange_loop.config.agent.loop.concurrency.max_parallel_steps,
        config=strange_loop.config,
        loop_id=ctx.state_manager.loop_id,
        clarification_detector=clarification_detector,
        clarification_capture=clarification_capture,
        clarification_loop_state_view=clarification_view,
        resume_routing=resume_routing,
        context_engine=ctx.ce,  # RFC-624 Phase 4
        step_brief_hydrator=step_brief_hydrator,
        checkpoint=checkpoint,
        goal_trace=ctx.goal_trace,
        fast_model=strange_loop._fast_llm,
        interaction_mode=getattr(ctx, "interaction_mode", None),
        clarification_mode=_resolved_clarification_mode(ctx),
        human_attached=relay is not None,
        interaction_mode_provider=lambda: getattr(ctx, "interaction_mode", None),
        pause_executions_by_step=await _collect_pause_executions(ctx),
        clarification_history_provider=lambda: state_dict.get("clarification_history"),
    )
    async for item in run_executor.execute(
        decision=decision,
        state=state,
    ):
        if isinstance(item, StepWaveQueued):
            await _emit_step_queued_for_steps(list(item.steps))
            for step in item.steps:
                await _record_ce_step_progress(ctx, step.id, kind="step_queued")
        elif isinstance(item, StepWaveStart):
            await _emit_step_started_for_steps(list(item.steps))
            for step in item.steps:
                await _record_ce_step_progress(ctx, step.id, kind="step_started")
        elif isinstance(item, tuple) and len(item) == _STREAM_CHUNK_LEN:
            # RFC-635: gate inline answers surface as custom chunks — record
            # them into clarification_history (same entry shape as the
            # station's await_clarification) so later veritas calls see prior
            # gate Q&A; other chunks forward as stream events.
            if _maybe_record_gate_answer(item, state, state_dict):
                continue
            await ctx.emit("stream_event", item)
        elif isinstance(item, StepCompletionReport):
            report_payload: dict[str, Any] = {
                "step_id": item.step_id,
                "summary": item.summary,
                "iteration": item.iteration,
                "last_agent_message": item.last_agent_message,
            }
            if item.reason is not None:
                report_payload["reason"] = item.reason
            await ctx.emit("step_completion_report", report_payload)
            await _record_ce_step_progress(
                ctx,
                item.step_id,
                kind="step_completion_report",
                detail={"reason": item.reason} if item.reason else None,
            )
        elif isinstance(item, StepRetryNotice):
            # Live in-execution retry: the step card stays `running`; the
            # binder patches retry meta onto the existing card.
            await ctx.emit(
                "step_retry",
                {
                    "step_id": item.step_id,
                    "attempt": item.attempt,
                    "max_attempts": item.max_attempts,
                    "error_preview": item.error_preview,
                    "prior_tool_calls": item.prior_tool_calls,
                    "prior_duration_ms": item.prior_duration_ms,
                    "next_backoff_ms": item.next_backoff_ms,
                    "context_percentage_consumed": float(item.context_percentage_consumed or 0.0),
                },
            )
            await _record_ce_step_progress(
                ctx,
                item.step_id,
                kind="step_retry",
                detail={
                    "attempt": item.attempt,
                    "max_attempts": item.max_attempts,
                    "prior_tool_calls": item.prior_tool_calls,
                },
            )
        elif isinstance(item, StepClarificationPause):
            # IG-843: persist the paused segment's work snapshot so the
            # resumed dispatch's close assessment sees the accumulated work.
            # IG-846: the pause events are the single source for which steps
            # this wave parked (the park routing below consumes the set).
            wave_paused_step_ids.add(item.step_id)
            await _persist_pause_snapshot(ctx, item)
        elif isinstance(item, StepExecutionRecord):
            step_results.append(item)
            await _record_and_emit_step_completed(
                ctx,
                result=item,
                step_desc=step_desc,
            )
            if item.hit_tool_budget:
                await _record_ce_step_progress(
                    ctx,
                    item.step_id,
                    kind="tool_budget_exhausted",
                    detail={"tool_call_count": item.tool_call_count},
                )

    fatal_errors = [r for r in step_results if r.error_type == "fatal"]
    if fatal_errors:
        logger.error(
            "Fatal error detected, aborting loop: %s",
            fatal_errors[0].error,
        )
        # RFC-214: write a `goal_interrupted` ledger marker so the next goal's
        # planning projection can bound this goal's partial segment and surface
        # what was done. Must precede checkpoint save/emit so the digest reads
        # the still-current loop state.
        from soothe.sloop.engine.completion.goal_interrupt_record import (
            append_goal_interrupted_ledger_pair,
        )

        await append_goal_interrupted_ledger_pair(
            ctx,
            reason="fatal_error",
            detail=fatal_errors[0].error or "",
        )
        if goal_record is not None:
            goal_record.status = "failed"
            goal_record.completed_at = datetime.now(UTC)
        checkpoint.status = "idle"
        checkpoint.thread_health_metrics.consecutive_goal_failures += 1
        checkpoint.thread_health_metrics.last_goal_status = "failed"
        await state_manager.save(checkpoint)
        await ctx.emit(
            "fatal_error",
            {
                "error": fatal_errors[0].error,
                "step_id": fatal_errors[0].step_id,
            },
        )
        return {"last_outcome": "fatal"}

    # Rate limit circuit breaker: track consecutive 429 failures
    _rate_limited = [r for r in step_results if _is_rate_limit_error(r.error)]
    _succeeded = [r for r in step_results if r.success]
    if _rate_limited and not _succeeded:
        checkpoint.thread_health_metrics.consecutive_rate_limit_errors += len(_rate_limited)
        logger.warning(
            "[Rate limit] %d step(s) rate-limited (consecutive=%d)",
            len(_rate_limited),
            checkpoint.thread_health_metrics.consecutive_rate_limit_errors,
        )
    elif _succeeded:
        checkpoint.thread_health_metrics.consecutive_rate_limit_errors = 0

    state.last_wave_tool_call_count = sum(r.tool_call_count for r in step_results)
    state.last_wave_subagent_task_count = sum(r.subagent_task_completions for r in step_results)
    state.last_wave_hit_subagent_cap = any(r.hit_subagent_cap for r in step_results)
    state.last_wave_hit_tool_budget = any(r.hit_tool_budget for r in step_results)
    state.last_wave_hit_identical_repeat = any(r.hit_identical_repeat for r in step_results)

    state.previous_plan = plan_result

    # RFC-624 Phase 4 Step 5: mirror previous_plan on CE goal
    if ctx.ce is not None and ctx.ce_goal_id:
        try:
            ctx.ce.set_previous_plan(ctx.ce_goal_id, plan_result)
            ctx.ce.defer_save()
        except Exception:
            logger.debug("[execute] CE set_previous_plan/save failed", exc_info=True)

    ctx.scratch.step_results = step_results

    # RFC-904: hoist decompose proposals off the ephemeral Executor onto scratch
    # so RECONCILE can commit after THREAD ends.
    proposals = getattr(run_executor, "decompose_proposals", None)
    if isinstance(proposals, list) and proposals:
        ctx.scratch.decompose_proposals.extend(list(proposals))
        logger.info(
            "[decompose] hoisted %d proposal(s) from executor → scratch (total=%d)",
            len(proposals),
            len(ctx.scratch.decompose_proposals),
        )
        proposals.clear()
    else:
        logger.debug(
            "[decompose] no proposals queued on executor (tool_budget_hit=%s)",
            getattr(state, "last_wave_hit_tool_budget", False),
        )

    # RFC-224: Check context window and compact if needed
    if checkpointer is not None and strange_loop.config is not None:
        try:
            context_manager = ContextWindowManager(checkpointer, strange_loop.config)
            compaction_result = await context_manager.maybe_compact(
                state.thread_id,
            )
            if compaction_result is not None:
                await ctx.emit(
                    STRANGE_LOOP_CONTEXT_COMPACTED,
                    {
                        "thread_id": compaction_result.thread_id,
                        "tokens_before": compaction_result.tokens_before,
                        "tokens_after": compaction_result.tokens_after,
                        "messages_removed": compaction_result.messages_removed,
                        "summary_preview": compaction_result.summary_preview,
                    },
                )
        except Exception:
            logger.warning(
                "[execute] Context compaction check failed for thread %s",
                state.thread_id,
                exc_info=True,
            )

    # IG-784: drain coverage-emitted user-decision gates (Eval steps that
    # reported the goal blocked on a user decision via `coverage_verdict`).
    # Enqueue each as a ClarificationRequest into the relay so the captured-
    # clarification block below routes to `await_clarification`. No execution
    # step is materialized — closes the b047 search_tools spiral where the
    # agent was handed a "present via ask_user" step brief.
    coverage_gates = getattr(run_executor, "coverage_clarifications", None)
    if coverage_gates and relay is not None and clarification_view is not None:
        from soothe.sloop.clarification.question_schema import QuestionSpec

        for gate in coverage_gates:
            raw_questions = gate.get("questions") or []
            questions = []
            for rq in raw_questions:
                try:
                    qs = rq if isinstance(rq, QuestionSpec) else QuestionSpec.model_validate(rq)
                except Exception:
                    logger.warning(
                        "[execute] skipping malformed coverage-gate question: %s",
                        rq,
                    )
                    continue
                questions.append(qs.model_dump())
            if not questions:
                continue
            if _coverage_gate_already_answered(
                questions,
                getattr(state, "clarification_history", None),
            ):
                logger.info(
                    "[execute] coverage-gate skipped (already answered in "
                    "clarification_history); eval envelope will use the prior "
                    "answer (questions=%d)",
                    len(questions),
                )
                continue
            gate_request = ClarificationRequest(
                questions=tuple(questions),
                origin_node=ORIGIN_COVERAGE_GATE,
                origin_interrupt_id=f"coverage-gate:{gate.get('reason', '')[:40]}",
                loop_state=clarification_view,
            )
            relay.inbox.enqueue(
                gate_request,
                resume_ticket=ResumeTicket(),
                step_id=getattr(getattr(ctx, "goal_record", None), "goal_id", None),
                goal_id=getattr(goal_record, "goal_id", None),
            )
            logger.info(
                "[execute] coverage-gate queued → await_clarification (questions=%d)",
                len(questions),
            )
        coverage_gates.clear()

    # Surface captured clarifications so the graph routes to
    # ``await_clarification`` instead of ``record_iteration``. The queue may
    # hold multiple entries; the head is mirrored into
    # ``pending_clarification`` and the full queue + resume tickets survive
    # via graph checkpoint.
    if clarification_capture.head is not None:
        # Persist the parked wave's non-paused outcomes BEFORE routing to
        # await_clarification: record_iteration never runs for this wave, so
        # without this write the finished siblings stay `active` in CE and
        # the resumed wave re-dispatches them from scratch (loop 3c5c).
        # IG-846: the paused set comes from this wave's pause events, not an
        # inbox scan — steps parked in earlier waves keep their queued entry
        # but are not re-announced/re-recorded on every park.
        paused_step_ids = set(wave_paused_step_ids)
        decompose_parent_ids = {
            getattr(p, "parent_step_id", None) for p in (ctx.scratch.decompose_proposals or [])
        }
        decompose_parent_ids.discard(None)
        for paused_step_id in paused_step_ids:
            await _record_ce_step_progress(ctx, paused_step_id, kind="clarification_paused")
        await _persist_wave_outcomes_on_park(
            ctx,
            step_results,
            paused_step_ids=paused_step_ids,
            decompose_parent_ids=decompose_parent_ids,
        )
        head_entry = clarification_capture.peek()
        assert head_entry is not None  # narrowed by head check above
        head_request = head_entry.request
        if relay is not None:
            result: dict[str, Any] = relay.project_to_channels(
                scratch=ctx.scratch, mark_parked_head=True
            )
        else:
            result = {}
        if allowlist_dirty:
            result["tool_approval_allowlist"] = current_allowlist

        # Emit clarification_requested early — before the graph routes to
        # await_clarification where interrupt() parks the stream. The
        # await_user node also emits (on non-resume turns), but its emit
        # races with interrupt() and the graph sentinel can end the stream
        # before the event traverses the worker→pusher→queue→coalescer→
        # broadcast pipeline. This early emit gives the event a full
        # graph-node transition to be delivered.
        #
        # Always emit here — even on resume turns. When the executor captures
        # a NEW interrupt during a resume (CoreAgent calls ask_user again
        # after resuming), the await_user node skips its own emit because
        # resume_turn=True, leaving this as the sole notification. Skipping
        # here would silence new clarifications captured mid-resume.
        step_id_for_card = ""
        if head_entry.resume_ticket is not None:
            step_id_for_card = str(getattr(head_entry.resume_ticket, "step_id", "") or "")
        from soothe.sloop.clarification.gate_kinds import build_requested_payload

        # `gate_kinds` owns the mode: a human gate announces `manual`, a
        # request veritas already answered announces `auto_confirm` with the
        # proposal so the surface can start its confirm window here, and an
        # unanswered auto request announces `auto` (the station re-announces
        # once veritas has answered or deferred).
        await ctx.emit(
            CLARIFICATION_REQUESTED,
            build_requested_payload(
                getattr(ctx, "clarification_policy", None),
                head_request,
                step_id=step_id_for_card,
            ),
        )

        logger.info(
            "[execute] %d clarification(s) queued; routing to await_clarification "
            "(head interrupt_id=%s)",
            len(clarification_capture),
            head_request.origin_interrupt_id[:16],
        )
        return result

    if resume_answer_payload is not None or planner_ask_answered_step_id is not None:
        # Successfully resumed from a prior clarification. The relay already
        # dequeued the head via consume_answer; project the dequeued inbox.
        # If the inbox still holds entries, route_after_execute routes back
        # to await_clarification for the next one.
        result: dict[str, Any] = {}
        if relay is not None:
            result.update(relay.clear_answers(scratch=ctx.scratch))
        if allowlist_dirty:
            result["tool_approval_allowlist"] = current_allowlist
        if clarification_capture:
            logger.info(
                "[execute] resume complete; %d clarification(s) remain in inbox",
                len(clarification_capture),
            )
        return result

    return {}
