"""Custom-event handlers for the TUI turn stream.

Each handler applies one wire custom event to the adapter and returns whether
the event was consumed. Handlers receive a `TurnEventContext` carrying the
per-turn state they may read or mutate; the turn loop syncs the mutable flags
back after each dispatch.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from soothe_client.core.events import (
    LOOP_CLARIFICATION_ANSWERED,
    LOOP_CLARIFICATION_DEFERRED,
    LOOP_CLARIFICATION_REQUESTED,
    STRANGE_LOOP_COMPLETED,
    STRANGE_LOOP_PLAN_DECISION,
    STRANGE_LOOP_PLAN_PHASE,
    STRANGE_LOOP_STARTED,
    STRANGE_LOOP_STEP_COMPLETED,
    STRANGE_LOOP_STEP_QUEUED,
    STRANGE_LOOP_STEP_STARTED,
    STREAM_END,
    WIRED_SUBAGENT_CANCELLED,
    WIRED_SUBAGENT_COMPLETED,
    WIRED_SUBAGENT_FAILED,
    WIRED_SUBAGENT_STARTED,
)
from soothe_client.core.subagent_wire import is_allowlisted_subagent_event_type
from soothe_client.ux.stream_tool_wire import TOOL_CALL_UPDATES_BATCH

from soothe_cli.display.error_text import condense_error_text
from soothe_cli.display.spinner_labels import (
    SPINNER_LABEL_EXECUTING,
    SPINNER_LABEL_INPUT,
    SPINNER_LABEL_SUBMITTING,
    SPINNER_LABEL_THINKING,
    map_plan_phase_spinner_label,
)
from soothe_cli.runtime.parse.tool_call_resolution import is_step_card_tool_scope
from soothe_cli.runtime.turn.prepare import STEP_DISPATCH_RETRY_EVENT, STEP_HEARTBEAT_EVENT
from soothe_cli.tui.hitl_vocabulary import ORIGIN_PLAN_MODE_REVIEW
from soothe_cli.tui.widgets.messages import (
    AppMessage,
    CognitionReasonMessage,
    CognitionStepMessage,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from soothe_cli.runtime.state.file_tracker import FileOpTracker
    from soothe_cli.runtime.state.session_stats import SessionStats, TurnEventStats
    from soothe_cli.runtime.state.step_router import StepTaskRouter
    from soothe_cli.tui.textual_adapter import TextualUIAdapter, TurnToolUiCoalescer

LLM_CALL_BOUNDARY = "soothe.cognition.llm.call.boundary"
STRANGE_LOOP_REASONED = "soothe.cognition.strange_loop.reasoned"

logger = logging.getLogger(__name__)


@dataclass
class TurnEventContext:
    """Per-turn state shared by custom-event handlers.

    Mutable flags live here so handlers can update them without the turn loop
    threading `nonlocal` declarations through every branch.
    """

    adapter: TextualUIAdapter
    data: dict[str, Any]
    event_type: str
    ns_key: tuple[Any, ...]
    router: StepTaskRouter
    ui_coalesce: TurnToolUiCoalescer
    file_op_tracker: FileOpTracker
    ev_stats: TurnEventStats
    turn_stats: SessionStats
    daemon_session: Any
    start_time: float
    pending_text_by_namespace: dict[tuple[Any, ...], str]
    assistant_message_by_namespace: dict[tuple[Any, ...], Any]
    goal_completion_stream_by_namespace: dict[tuple[Any, ...], Any]
    pending_tool_calls_lc: dict[str, dict[str, Any]]
    streaming_overlay: dict[str, dict[str, Any]]
    clarification_mode: str | None
    helpers: Any
    clarification_pending: bool = False
    goal_completed_logged: bool = False
    goal_loop_start_monotonic: float | None = None
    summarization_in_progress: bool = False
    mounted_error_texts: set[str] = field(default_factory=set)
    """Condensed error banners already mounted this turn (exact-text dedupe)."""
    handled: bool = field(default=False, init=False)

    def handled_event(self) -> None:
        """Mark the current event as consumed (skip fallthrough routing)."""
        self.handled = True


async def _handle_heartbeat(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    if ctx.summarization_in_progress:
        await h._replace_stale_offloading_spinner(
            ctx.adapter,
            event_type=ctx.event_type,
            data=ctx.data,
            goal_loop_start_monotonic=ctx.goal_loop_start_monotonic,
            turn_start_monotonic=ctx.start_time,
            clarification_pending=ctx.clarification_pending,
        )
    ctx.handled_event()


async def _handle_card_wire_frame(ctx: TurnEventContext) -> None:
    apply_card = ctx.adapter._apply_card_wire_frame
    if callable(apply_card) and await apply_card(ctx.data):
        ctx.handled_event()


async def _handle_tool_call_updates_batch(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    updates = ctx.data.get("updates")
    if isinstance(updates, list):
        for upd in updates:
            if isinstance(upd, dict):
                await h.apply_tool_call_wire_update(
                    ctx.adapter,
                    ctx.router,
                    data=upd,
                    ns_key=ctx.ns_key,
                    pending_tool_calls_lc=ctx.pending_tool_calls_lc,
                    streaming_overlay=ctx.streaming_overlay,
                    ui_coalesce=ctx.ui_coalesce,
                    file_op_tracker=ctx.file_op_tracker,
                )
    ctx.handled_event()


async def _handle_tool_call_wire_update(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    if await h.apply_tool_call_wire_update(
        ctx.adapter,
        ctx.router,
        data=ctx.data,
        ns_key=ctx.ns_key,
        pending_tool_calls_lc=ctx.pending_tool_calls_lc,
        streaming_overlay=ctx.streaming_overlay,
        ui_coalesce=ctx.ui_coalesce,
        file_op_tracker=ctx.file_op_tracker,
    ):
        ctx.handled_event()


async def _handle_error(ctx: TurnEventContext) -> None:
    # Fatal-error payloads carry the full traceback; the TUI shows the message only.
    error_text = condense_error_text(
        ctx.data.get("error") or ctx.data.get("message") or "Agent error"
    )
    ctx.adapter.finalize_pending_tools_with_error(error_text)
    ctx.adapter.finalize_pending_steps_with_error(error_text)
    # A single failure can cascade into several `fatal_error` events. Exact
    # repeats of an already-mounted banner are dropped; any different error
    # text still gets its own banner.
    if error_text not in ctx.mounted_error_texts:
        ctx.mounted_error_texts.add(error_text)
        await ctx.adapter._mount_message(AppMessage(error_text))
    if ctx.adapter._set_spinner:
        await ctx.adapter._set_spinner(None)
    ctx.handled_event()


async def _handle_strange_loop_started(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    adapter = ctx.adapter
    if not ctx.ns_key:
        ctx.goal_loop_start_monotonic = time.monotonic()
        # The exec goal started — clear the plan-approve follow-on flag so the
        # spinner no longer treats this as a submit gap.
        adapter._plan_approve_follow_on_pending = False
        if adapter._set_spinner:
            await adapter._set_spinner(
                SPINNER_LABEL_THINKING,
                turn_start_mono=ctx.goal_loop_start_monotonic,
                reset_turn_start_only=True,
            )
        ctx.ui_coalesce.execute_wave_active = True
        adapter._last_completed_main_step_execute_prose = ""
        adapter._last_main_flushed_assistant_prose = ""
        goal = str(ctx.data.get("goal", "")).strip()
        await h._ensure_goal_tree_message(adapter, goal=goal)
    pending_text = ctx.pending_text_by_namespace.get(ctx.ns_key, "")
    if pending_text:
        await h._flush_assistant_text_ns(
            adapter,
            pending_text,
            ctx.ns_key,
            ctx.assistant_message_by_namespace,
            router=ctx.router,
        )
        ctx.pending_text_by_namespace[ctx.ns_key] = ""
        ctx.assistant_message_by_namespace.pop(ctx.ns_key, None)
    ctx.handled_event()


async def _handle_stream_end(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    scope = str(ctx.data.get("scope", ""))
    # Cancel flags come from DaemonSession when STREAM_END is observed on the
    # wire; do not re-parse reasons here.
    if scope == "turn" or str(ctx.data.get("phase", "")) == "goal_completion":
        await h._finalize_goal_completion_streams(
            ctx.adapter,
            goal_completion_stream_by_namespace=ctx.goal_completion_stream_by_namespace,
            assistant_message_by_namespace=ctx.assistant_message_by_namespace,
            goal_loop_start_monotonic=ctx.goal_loop_start_monotonic,
            turn_start_monotonic=ctx.start_time,
        )
    ctx.handled_event()


async def _handle_strange_loop_completed(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    adapter = ctx.adapter
    data = ctx.data
    # Turn-end authoritative total reconciles the live counter before the turn
    # baseline is committed.
    h._apply_backend_loop_tokens_event(adapter, data, source="completed")
    if not ctx.ns_key:
        # Loop completion is the last frame most clients observe: the turn ends
        # here and the drain window usually closes before ``scope=turn``
        # arrives. Close any synthesis card now rather than leaving it
        # streaming plain text with a running dot.
        await h._finalize_goal_completion_streams(
            adapter,
            goal_completion_stream_by_namespace=ctx.goal_completion_stream_by_namespace,
            assistant_message_by_namespace=ctx.assistant_message_by_namespace,
            goal_loop_start_monotonic=ctx.goal_loop_start_monotonic,
            turn_start_monotonic=ctx.start_time,
        )
        # Root goal terminal: the loop graph is no longer paused, so any
        # clarification / tool-approval card left unsubmitted by an earlier
        # suspended goal (answered as a new goal, cancelled, or consumed
        # server-side) is stale. Release it or ``_queue_drain_blocked()``
        # latches and locally queued goals never drain.
        if await h._release_stale_clarification_state(adapter):
            ctx.clarification_pending = False
        follow_on = data.get("follow_on") if isinstance(data, dict) else None
        # Park user-confirmed handoffs for the follow-up bar; auto handoffs
        # (plan approve) execute without the bar.
        adapter._pending_follow_on = (
            dict(follow_on)
            if isinstance(follow_on, dict) and follow_on.get("confirmation") == "user"
            else None
        )
        auto_handoff = h._is_auto_follow_on(follow_on)
        # Terminal footer: an auto handoff enqueues its exec goal immediately,
        # so the successor turn re-anchors the goal tree and a "Done" footer
        # here would flash misleadingly. A user-confirmed handoff parks
        # instead — the goal itself finished, so the footer renders with a
        # muted "answered — execution pending" label (the follow-up bar is the
        # pending action) and the stream-end safety net sees a terminal tree
        # instead of marking the goal interrupted.
        if adapter._goal_tree_message is not None and not auto_handoff:
            footer_status = (
                "answered — execution pending"
                if adapter._pending_follow_on
                else str(data.get("status", "done"))
            )
            goal_elapsed_start = h._goal_loop_elapsed_start(
                goal_loop_start_monotonic=ctx.goal_loop_start_monotonic,
                turn_start_monotonic=ctx.start_time,
            )
            goal_duration_ms = (
                max(0, int((time.monotonic() - goal_elapsed_start) * 1000))
                if goal_elapsed_start is not None
                else None
            )
            adapter._goal_tree_message.set_loop_finished(
                status=footer_status,
                goal_progress=str(data.get("goal_progress", "")),
                completion_summary=str(
                    data.get("completion_summary", "") or data.get("evidence_summary", "") or ""
                ),
                total_steps=int(data.get("total_steps", 0) or 0),
                duration_ms=goal_duration_ms,
            )
        if not ctx.goal_completed_logged:
            h._log_goal_completed_event_stats(
                ctx.ev_stats,
                ctx.turn_stats,
                ctx.daemon_session,
                status=str(data.get("status", "done")),
                goal_progress=str(data.get("goal_progress", "")),
                total_steps=int(data.get("total_steps", 0) or 0),
                elapsed_seconds=time.monotonic() - ctx.start_time,
            )
            ctx.goal_completed_logged = True
        # Loop is done even if the WS turn stream is slow to close — do not
        # leave the thinking row spinning. Exception: an auto handoff (plan
        # approve) means the daemon is about to enqueue the exec goal. Keep the
        # "Submitting" spinner alive so the thinking row stays active through
        # the plan→exec transition; the exec goal's ``STRANGE_LOOP_STARTED``
        # will re-anchor and replace it. A user-confirmed handoff parks
        # instead — nothing is enqueued, so the spinner must drop and the
        # follow-up bar carries the turn's terminal state.
        if adapter._set_spinner and not ctx.clarification_pending:
            if auto_handoff:
                adapter._plan_approve_follow_on_pending = True
                await adapter._set_spinner(SPINNER_LABEL_SUBMITTING)
            else:
                await adapter._set_spinner(None)
    ctx.handled_event()


async def _handle_clarification(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    adapter = ctx.adapter
    data = ctx.data
    event_type = ctx.event_type
    origin_node = str(data.get("origin_node") or "")
    plan_path = str(data.get("plan_path") or "")
    plan_markdown = str(data.get("plan_markdown") or "")
    ctx.clarification_pending = True
    # Persist on the adapter so the next ``send_turn`` attaches
    # ``clarification_answer=True`` and the input UI can hint at it.
    adapter._clarification_pending = True
    if (
        event_type == LOOP_CLARIFICATION_REQUESTED
        and origin_node == ORIGIN_PLAN_MODE_REVIEW
        and not plan_path.strip()
        and not plan_markdown.strip()
    ):
        # A body-less plan review must still surface: the loop is parked on the
        # answer, so dropping the event leaves the operator with no decision
        # surface *and* no `clarification_answer` flag — the next typed prompt
        # would start a new goal instead of resuming the review. Mount anyway;
        # `_mount_manual_clarification_input` reuses an existing card for the
        # same origin, so re-emits do not duplicate the surface.
        logger.warning("plan review clarification without plan body; mounting degraded card")
    if event_type == LOOP_CLARIFICATION_REQUESTED:
        raw_questions = data.get("questions") or []
        # Preserve structured dicts for all origins (HITL origins now emit
        # QuestionSpec dicts too).
        questions_list = [
            q
            for q in raw_questions
            if (q.get("question", "").strip() if isinstance(q, dict) else str(q).strip())
        ]
        if questions_list and h._should_show_clarification_prompt(
            event_data=data, fallback_mode=ctx.clarification_mode
        ):
            await h._mount_manual_clarification_input(
                adapter,
                questions=questions_list,
                origin_node=origin_node,
                plan_path=plan_path,
                plan_markdown=plan_markdown,
                step_id=str(data.get("step_id") or ""),
                auto_answer=h._auto_answer_of(data),
                auto_confidence=h._auto_confidence_of(data),
                confirm_timeout_s=h._confirm_timeout_of(data),
            )
            if adapter._pause_spinner:
                await adapter._pause_spinner(SPINNER_LABEL_INPUT)
    elif event_type == LOOP_CLARIFICATION_DEFERRED:
        deferred_reason = str(data.get("reason") or "")
        for step_widget in adapter._current_step_messages.values():
            if step_widget._status == "running":  # noqa: SLF001
                step_widget.set_clarification_deferred(deferred_reason)
                break
        if adapter._pause_spinner:
            await adapter._pause_spinner(SPINNER_LABEL_INPUT)
    ctx.handled_event()


async def _handle_clarification_answered(ctx: TurnEventContext) -> None:
    adapter = ctx.adapter
    data = ctx.data
    ctx.clarification_pending = False
    adapter._clarification_pending = False
    # An answer applied without this card's own submission (e.g. the confirm
    # window disabled) closes any still-open card from the answers carried on
    # the event.
    answered_questions = data.get("questions")
    answered_list = data.get("answers")
    if isinstance(answered_list, list) and answered_list:
        for _w in list(adapter._clarification_input_by_step.values()):
            if not getattr(_w, "_submitted", False) and (
                not isinstance(answered_questions, list)
                or answered_questions == list(_w._questions)
            ):
                _w.mark_answered_externally(
                    [str(a) for a in answered_list],
                    source=str(data.get("source") or "veritas"),
                )
    # Evict already-submitted clarification cards so a later approval for a
    # different step is not deduped against this answered one (the loop would
    # otherwise park in await_clarification with no visible prompt).
    adapter._clarification_input_by_step = {
        _k: _w
        for _k, _w in adapter._clarification_input_by_step.items()
        if not getattr(_w, "_submitted", False)
    }
    if adapter._resume_spinner:
        await adapter._resume_spinner()
    ctx.handled_event()


async def _handle_plan_decision(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    adapter = ctx.adapter
    data = ctx.data
    raw_steps = data.get("steps")
    if ctx.ns_key:
        return
    if isinstance(raw_steps, list):
        execution_mode = str(data.get("execution_mode", "")).strip()
        adapter._last_plan_execution_mode = execution_mode or None
        task_complexity = str(data.get("task_complexity") or "").strip()
        h._record_plan_step_dag(adapter, raw_steps)
        adapter._execute_wave_total = len(raw_steps)
        done_steps = int(data.get("done_steps", 0) or 0)
        adapter._execute_wave_completed = min(done_steps, len(raw_steps))
        await h.cleanup_stale_plan_step_cards(adapter, steps=raw_steps)
        if adapter._goal_tree_message is None:
            await h._ensure_goal_tree_message(adapter)
        tree = adapter._goal_tree_message
        if tree is not None:
            tree.sync_plan_steps(raw_steps)
            if task_complexity:
                tree.set_task_complexity(task_complexity)
        if execution_mode == "parallel":
            ctx.ui_coalesce.execute_wave_active = True
    ctx.handled_event()


async def _handle_step_queued(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    step_id = str(ctx.data.get("step_id", "")).strip()
    description = str(ctx.data.get("description", "")).strip()
    if step_id and not ctx.ns_key:
        h._sync_goal_tree_step_phase(ctx.adapter, step_id, "queued", description=description)
    ctx.handled_event()


async def _handle_step_started(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    adapter = ctx.adapter
    data = ctx.data
    ctx.ui_coalesce.execute_wave_active = True
    step_id = str(data.get("step_id", "")).strip()
    description = str(data.get("description", "")).strip()
    h.logger.debug("[STEP_STARTED] received step_id=%s ns=%r", step_id, ctx.ns_key)
    if step_id:
        pending_text = ctx.pending_text_by_namespace.get(ctx.ns_key, "")
        if pending_text:
            await h._flush_assistant_text_ns(
                adapter,
                pending_text,
                ctx.ns_key,
                ctx.assistant_message_by_namespace,
                router=ctx.router,
            )
            ctx.pending_text_by_namespace[ctx.ns_key] = ""
            ctx.assistant_message_by_namespace.pop(ctx.ns_key, None)
        h._finalize_stuck_dependency_predecessors(
            adapter,
            ctx.router,
            next_step_id=step_id,
            ns_key=ctx.ns_key,
        )
        _, step_widget = h._lookup_step_card(adapter, step_id)
        if step_widget is None:
            step_widget = CognitionStepMessage(
                step_id=step_id,
                description=description or "(step)",
                interaction_mode=adapter.interaction_mode,
                id=f"step-{uuid.uuid4().hex[:8]}",
            )
            await adapter._mount_message(step_widget)
            adapter._current_step_messages[step_id] = step_widget
        elif description:
            step_widget.set_description(description)
        step_widget.set_running()
        if not ctx.ns_key:
            h._sync_goal_tree_step_phase(adapter, step_id, "running", description=description)
        adapter._step_by_namespace[ctx.ns_key] = step_widget
        ctx.router.on_step_started(step_id)
        if adapter._set_spinner and not ctx.clarification_pending:
            await adapter._set_spinner(
                SPINNER_LABEL_EXECUTING,
                hint_extra=h._execute_progress_hint(adapter),
            )
        h.logger.debug("[STEP_STARTED] step_card step_id=%s ns=%r", step_id, ctx.ns_key)
        ctx.router.route_pending_main_tools(
            adapter._current_step_messages,
            adapter._tool_to_step,
            adapter._tool_display_by_call_id,
        )
        ctx.router.route_pending_subgraph_tools(
            adapter._current_step_messages,
            adapter._tool_to_step,
            adapter._tool_display_by_call_id,
        )
        ctx.handled_event()


async def _handle_step_completed(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    adapter = ctx.adapter
    data = ctx.data
    step_id = str(data.get("step_id", "")).strip()
    h._apply_backend_loop_tokens_event(adapter, data, source="step_completed", step_id=step_id)
    if step_id:
        # Drain buffered tools that still reference this step (or its sibling
        # parallel steps) while the widget is reachable via
        # ``_current_step_messages`` and ``active_step_ids`` still includes
        # in-flight siblings. Running this BEFORE ``on_step_completed``
        # prevents the single-active-step fallback in
        # ``route_pending_main_tools`` from misrouting non-unified tools to
        # the only remaining sibling.
        ctx.router.route_pending_main_tools(
            adapter._current_step_messages,
            adapter._tool_to_step,
            adapter._tool_display_by_call_id,
        )
        ctx.router.route_pending_subgraph_tools(
            adapter._current_step_messages,
            adapter._tool_to_step,
            adapter._tool_display_by_call_id,
        )
        ctx.router.on_step_completed(step_id)
        if adapter._execute_wave_total > 0:
            adapter._execute_wave_completed = min(
                adapter._execute_wave_completed + 1, adapter._execute_wave_total
            )
        pending_text = ctx.pending_text_by_namespace.get(ctx.ns_key, "")
        if pending_text:
            await h._flush_assistant_text_ns(
                adapter,
                pending_text,
                ctx.ns_key,
                ctx.assistant_message_by_namespace,
                router=ctx.router,
            )
            ctx.pending_text_by_namespace[ctx.ns_key] = ""
            ctx.assistant_message_by_namespace.pop(ctx.ns_key, None)
        success = bool(data.get("success", True))
        duration_ms = int(data.get("duration_ms", 0))
        tool_call_count = int(data.get("tool_call_count", 0))
        summary = str(data.get("summary", "") or data.get("output_preview", "") or "")
        if not summary.strip():
            summary = "Failed" if not success else "Done"
        h._finalize_task_rows_for_step(adapter, step_id, success=success)
        widget = h._pop_step_card_from_adapter(adapter, step_id)
        if widget is None:
            h.logger.warning("step.completed for %s but no tracked step card found", step_id)
        if widget is not None:
            if adapter._step_by_namespace.get(ctx.ns_key) is widget:
                adapter._step_by_namespace.pop(ctx.ns_key, None)
            stale_tool_ids = [k for k, sw in adapter._tool_to_step.items() if sw is widget]
            for k in stale_tool_ids:
                adapter._tool_to_step.pop(k, None)
            for k, parent in list(adapter._tool_display_by_call_id.items()):
                if parent is widget:
                    adapter._tool_display_by_call_id.pop(k, None)
            # Log step completion with tool stats details
            h._log_step_completion_stats(
                h.logger, step_id, widget, success, duration_ms, tool_call_count
            )
            context_pct = data.get("context_percentage_consumed")
            if isinstance(context_pct, (int, float)) and context_pct > 0:
                widget.set_context_pct(float(context_pct))
            widget.set_complete(
                success, duration_ms, tool_call_count, summary, reason=str(data.get("reason") or "")
            )
            if not ctx.ns_key and adapter._goal_tree_message is not None:
                adapter._goal_tree_message.complete_step(
                    step_id,
                    success,
                    duration_ms,
                    tool_call_count,
                    summary,
                    input_tokens=widget._input_tokens,
                    output_tokens=widget._output_tokens,
                )
            clarification = data.get("clarification")
            if isinstance(clarification, dict) and success:
                raw_questions = clarification.get("questions") or []
                raw_answers = clarification.get("answers") or []
                confidence = clarification.get("confidence")
                widget.set_clarification_details(
                    questions=[str(q) for q in raw_questions],
                    answers=[str(a) for a in raw_answers],
                    source=str(clarification.get("source") or ""),
                    confidence=(float(confidence) if confidence is not None else None),
                )
            if not ctx.ns_key:
                adapter._last_completed_main_step_execute_prose = (
                    widget.last_completed_execute_prose
                )
        if adapter._set_spinner and not ctx.clarification_pending:
            await h._maybe_set_thinking_spinner(
                adapter, clarification_pending=ctx.clarification_pending
            )
        ctx.handled_event()


async def _handle_llm_call_boundary(ctx: TurnEventContext) -> None:
    adapter = ctx.adapter
    widget = None
    if ctx.ns_key:
        widget = adapter._step_by_namespace.get(ctx.ns_key)
    if widget is None:
        for step_widget in adapter._current_step_messages.values():
            if step_widget._status == "running":  # noqa: SLF001
                widget = step_widget
                break
    if widget is not None and hasattr(widget, "start_new_reasoning_line"):
        widget.start_new_reasoning_line()
    ctx.handled_event()


async def _handle_plan_phase(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    label = str(ctx.data.get("label", "")).strip()
    h._apply_backend_loop_tokens_event(ctx.adapter, ctx.data, source="plan_phase")
    if label and ctx.adapter._set_spinner:
        await ctx.adapter._set_spinner(map_plan_phase_spinner_label(label))
    elif label:
        ctx.adapter._update_status(label)
    ctx.handled_event()


async def _handle_subagent_started(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    await h._mount_orphan_subagent_card(
        ctx.adapter,
        subagent=str(ctx.data.get("subagent") or ""),
        invocation_id=str(ctx.data.get("invocation_id") or ""),
        step_id=str(ctx.data.get("step_id") or ""),
        description=str(ctx.data.get("description") or ""),
    )
    # Orphan card owns progress; demote thinking row.
    if ctx.adapter._set_spinner and not ctx.clarification_pending:
        await ctx.adapter._set_spinner(None)
    ctx.handled_event()


async def _handle_subagent_terminal(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    success = ctx.event_type == WIRED_SUBAGENT_COMPLETED
    summary = str(
        ctx.data.get("summary")
        or (
            "Done"
            if success
            else ("Cancelled" if ctx.event_type == WIRED_SUBAGENT_CANCELLED else "Failed")
        )
    ).strip()
    h._complete_orphan_subagent_card(
        ctx.adapter,
        invocation_id=str(ctx.data.get("invocation_id") or ""),
        success=success,
        duration_ms=int(ctx.data.get("duration_ms") or 0),
        summary=summary or ("Done" if success else "Failed"),
    )
    if ctx.adapter._set_spinner and not ctx.clarification_pending:
        await ctx.adapter._set_spinner(None)
    ctx.handled_event()


async def _handle_reasoned(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    data = ctx.data
    assessment_reasoning = str(data.get("assessment_reasoning", "")).strip()
    plan_reasoning = str(data.get("plan_reasoning", "")).strip()
    if not assessment_reasoning and not plan_reasoning:
        ctx.handled_event()
        return
    pending_text = ctx.pending_text_by_namespace.get(ctx.ns_key, "")
    if pending_text:
        await h._flush_assistant_text_ns(
            ctx.adapter,
            pending_text,
            ctx.ns_key,
            ctx.assistant_message_by_namespace,
            router=ctx.router,
        )
        ctx.pending_text_by_namespace[ctx.ns_key] = ""
        ctx.assistant_message_by_namespace.pop(ctx.ns_key, None)
    pa_raw = data.get("plan_action", "")
    plan_action = pa_raw if pa_raw in ("keep", "new") else ""
    plan_widget = CognitionReasonMessage(
        status=str(data.get("status", "")),
        iteration=int(data.get("iteration", 0)),
        plan_action=str(plan_action),
        assessment_reasoning=assessment_reasoning,
        plan_reasoning=plan_reasoning,
        last_agent_message=str(data.get("last_agent_message", "") or "").strip(),
        id=f"plan-{uuid.uuid4().hex[:8]}",
    )
    await ctx.adapter._mount_message(plan_widget)
    ctx.handled_event()


async def _handle_fallthrough(ctx: TurnEventContext) -> None:
    h = ctx.helpers
    event_type = ctx.event_type
    if ctx.ns_key and not is_step_card_tool_scope(ns_key=ctx.ns_key):
        ctx.router.on_subgraph_namespace(ctx.ns_key)
    # orphan intake-only wire events carry invocation_id without a
    # task-namespace binding.
    if (
        event_type.startswith("soothe.subagent.")
        and is_allowlisted_subagent_event_type(event_type)
        and h._route_orphan_wire_event(ctx.adapter, event_type=event_type, data=ctx.data)
    ):
        ctx.handled_event()
        return
    task_scope = ctx.router.resolve_task_scope(ctx.ns_key)
    if (
        task_scope
        and event_type.startswith("soothe.subagent.")
        and is_allowlisted_subagent_event_type(event_type)
    ):
        if h._route_subagent_wire_event(
            ctx.adapter, event_type=event_type, data=ctx.data, task_scope=task_scope
        ):
            ctx.handled_event()


async def _dispatch_exact(ctx: TurnEventContext) -> None:
    """Run the handler registered for the exact event type, if any."""
    handler = _EXACT_HANDLERS.get(ctx.event_type)
    if handler is not None:
        await handler(ctx)


_EXACT_HANDLERS: dict[str, Callable[[TurnEventContext], Awaitable[None]]] = {
    STRANGE_LOOP_STARTED: _handle_strange_loop_started,
    STREAM_END: _handle_stream_end,
    STRANGE_LOOP_COMPLETED: _handle_strange_loop_completed,
    LOOP_CLARIFICATION_REQUESTED: _handle_clarification,
    LOOP_CLARIFICATION_DEFERRED: _handle_clarification,
    LOOP_CLARIFICATION_ANSWERED: _handle_clarification_answered,
    STRANGE_LOOP_PLAN_DECISION: _handle_plan_decision,
    STRANGE_LOOP_STEP_QUEUED: _handle_step_queued,
    STRANGE_LOOP_STEP_STARTED: _handle_step_started,
    STRANGE_LOOP_STEP_COMPLETED: _handle_step_completed,
    LLM_CALL_BOUNDARY: _handle_llm_call_boundary,
    STRANGE_LOOP_PLAN_PHASE: _handle_plan_phase,
    WIRED_SUBAGENT_STARTED: _handle_subagent_started,
    WIRED_SUBAGENT_COMPLETED: _handle_subagent_terminal,
    WIRED_SUBAGENT_FAILED: _handle_subagent_terminal,
    WIRED_SUBAGENT_CANCELLED: _handle_subagent_terminal,
    STRANGE_LOOP_REASONED: _handle_reasoned,
}


async def dispatch_custom_event(ctx: TurnEventContext) -> None:
    """Apply one wire custom event to the adapter.

    Generic wire appliers run first (heartbeat, card frames, tool-call wire
    updates, error frames), then the exact-type handler, then subagent wire
    fallthrough. Heartbeat, batch-update, and error frames consume the event
    unconditionally; other appliers and exact handlers consume it only when
    they set ``ctx.handled``, otherwise dispatch falls through.
    """
    event_type = ctx.event_type

    if event_type in (STEP_HEARTBEAT_EVENT, STEP_DISPATCH_RETRY_EVENT):
        await _handle_heartbeat(ctx)
        return

    await _handle_card_wire_frame(ctx)
    if ctx.handled:
        return

    if event_type == TOOL_CALL_UPDATES_BATCH:
        await _handle_tool_call_updates_batch(ctx)
        return

    await _handle_tool_call_wire_update(ctx)
    if ctx.handled:
        return

    if event_type.startswith("soothe.error"):
        await _handle_error(ctx)
        return

    await _dispatch_exact(ctx)
    if ctx.handled:
        return

    await _handle_fallthrough(ctx)


__all__ = [
    "LLM_CALL_BOUNDARY",
    "STRANGE_LOOP_REASONED",
    "TurnEventContext",
    "dispatch_custom_event",
]
