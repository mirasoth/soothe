"""Execute phase logic for StrangeLoop."""

from __future__ import annotations

import asyncio
import logging
import random
import time
import traceback
from collections import deque
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolMessage
from langgraph.errors import GraphInterrupt, GraphRecursionError
from langgraph.types import Command, Interrupt

# Import registry directly (removed ToolConcurrencyMiddleware from stack)
from soothe_nano.middleware.tool_call_args_registry import init_tool_call_args_registry
from soothe_nano.middleware.tool_optimization import (
    get_tool_reuse_metrics_snapshot,
    init_tool_reuse_scope,
)
from soothe_nano.protocols.routing import TaskComplexity
from soothe_nano.tools.metadata import get_outcome_type
from soothe_nano.utils.text_preview import (
    create_output_summary,
    log_preview,
    preview,
    preview_first,
)

from soothe.config.constants import (
    DEFAULT_CODE_EXEC_MAX_OUTPUT_CHARS,
    DEFAULT_IDENTICAL_TOOL_CALL_THRESHOLD,
    DEFAULT_MAX_TOOL_CALLS_PER_STEP,
    DEFAULT_TOOL_BUDGET_SCOPE,
    DEFAULT_TOOL_CALL_BUDGET_BY_COMPLEXITY,
    DEFAULT_TOOL_OUTPUT_CHARS,
)
from soothe.prompts import TODO_CONTINUATION_USER_HINT
from soothe.sloop.clarification.detector import ClarificationDetector
from soothe.sloop.clarification.directive_history import prior_answers_for_questions
from soothe.sloop.clarification.gate_kinds import AskUserResumeMarker
from soothe.sloop.clarification.interrupt_kinds import (
    is_clarification_interrupt_payload,
)
from soothe.sloop.clarification.origins import ORIGIN_EXECUTE, ORIGIN_TOOL_APPROVAL
from soothe.sloop.clarification.protocol import ClarificationOrigin, LoopStateView
from soothe.sloop.engine.completion.continuation_context import (
    build_continuation_execution_hints,
    ledger_goal_completion_text,
)
from soothe.sloop.engine.execute.act_wave_finalize import (
    DELEGATE_FINAL_WAVE_CAP,
    _aggregate_tool_calls_from_step_messages,
    _first_arg_head_for_tool_call,
    _last_tool_result_block,
    _outcome_summary_text,
    compute_act_wave_finalize,
    is_error_tool_result_text,
    provenance_is_task_delegate,
)
from soothe.sloop.engine.execute.graph_interrupt import (
    _MAX_INTERRUPT_ITERATIONS,
    _STREAM_HEARTBEAT_SENTINEL,
    STEP_DISPATCH_RETRY_EVENT,
    STEP_HEARTBEAT_EVENT,
    DispatchTimeoutError,
    GraphStreamChunkReader,
)
from soothe.sloop.engine.execute.metadata_generator import (
    PLANNER_OUTCOME_PREVIEW_CAP,
)
from soothe.sloop.engine.execute.step_deliverable import (
    StepDeliverableVerdict,
    evaluate_step_deliverable,
    resolve_step_deliverable_spec,
    step_has_deliverable_gate,
)
from soothe.sloop.engine.execute.step_failure import (
    classify_error_severity,
    extract_error_message,
    failure_mode_signature,
)
from soothe.sloop.engine.execute.step_predecessor_context import (
    build_prior_step_evidence,
    dependent_hints,
    prior_steps_block,
    step_needs_brief_hydration,
)
from soothe.sloop.engine.execute.step_wave_types import (
    _DELEGATE_FINAL_PER_TASK_CAP,
    _TUPLE_LEN,
    TOOL_BUDGET_EXHAUSTED,
    StepClarificationPause,
    StepCompletionReport,
    StepResumeRouting,
    StepRetryNotice,
    StepWaveQueued,
    StepWaveStart,
    StreamEvent,
    ToolOutcome,
    _ExecuteStepResult,
    _fan_out_event,
    _first_tool_error,
    _ParallelLiveQueueItem,
    _ParallelStepDone,
    _PendingInterruptFetch,
    _StepCaptureState,
    _StreamCollectChunk,
    gather_failed,
    gather_slot,
    no_tool_succeeded,
)
from soothe.sloop.engine.execute.stream_budget import (
    _IDENTICAL_REPEAT_EXEMPT,
    _MAX_REPEAT_CYCLE_PERIOD,
    ToolCallEntry,
    _ActStreamBudget,
    _stable_tool_args_key,
    detect_repeat_cycle,
)
from soothe.sloop.engine.execute.thread_selection import _select_thread_for_step
from soothe.sloop.engine.execute.todo_continuation import (
    TodoContinuation,
    format_unfinished_todos,
)
from soothe.sloop.engine.execute.tool_call_args import (
    ToolCallArgsCollector,
    ToolCallWireStreamTracker,
    enrich_wire_updates_with_collector,
    filter_redundant_stream_tool_updates,
    format_args_for_log,
    format_todos_for_log,
    wire_updates_from_ai_message,
)
from soothe.sloop.engine.execute.tool_call_enrichment import (
    _backfill_args,
    _enrich_task_kwargs,
    _stringify_chunk_args,
)
from soothe.sloop.engine.execute.tool_call_id import (
    _rewrite_tool_call_ids_to_unified,
    _rewrite_tool_message_tool_call_id,
    _SubgraphNamespaceTaskBinder,
    stamped_step_metadata,
)
from soothe.sloop.relay.inbox import RelayInbox
from soothe.sloop.relay.outbox import build_auto_resume_payload
from soothe.sloop.relay.ticket import ResumeTicket
from soothe.sloop.state.schemas import (
    AgentDecision,
    LoopState,
    PriorProgressDigest,
    StepAction,
    StepExecutionRecord,
    ToolCallHead,
    WaveStepProgress,
)
from soothe.sloop.utils.config_keys import (
    SOOTHE_ASK_USER_RESUME_KEY,
    SOOTHE_VERITAS_LOOP_ID_KEY,
    SOOTHE_VERITAS_LOOP_VIEW_KEY,
)
from soothe.sloop.utils.goal_text import resolve_planning_goal, resolve_user_request
from soothe.sloop.utils.messages import (
    LoopAIMessage,
    LoopHumanMessage,
    _record_ledger_message,
)
from soothe.sloop.utils.network_errors import (
    format_transient_error as _format_transient_error,
)
from soothe.sloop.utils.network_errors import (
    is_transient_error as _is_transient_error,
)
from soothe.utils.messages import (
    extract_text_from_message_content,
    join_text_fragments,
)
from soothe.ux.execute_namespace import (
    is_step_level_execute_namespace_key,
)

if TYPE_CHECKING:
    from soothe_nano.protocols.core_agent import CoreAgentProtocol

    from soothe.config import SootheConfig
    from soothe.sloop.engine.execute.step_completion_report import StepCompletionOutput

logger = logging.getLogger(__name__)


# Tail cap for the prior-hop AI text stashed in the step outcome; the report
# validator consumes it as self-containedness context.
_PRIOR_AI_OUTPUT_CAP = 4000

# IG-845: bound of the resolved final assistant text recorded on the outcome
# (`final_answer`) for coverage evidence / close assessment.
_FINAL_ANSWER_OUTCOME_CAP = 2000

# Per-key bound keeps one long outcome field from crowding out the tool heads
# in the step-completion report producer input.
_REPORT_OUTCOME_PART_CAP = 600

_COMPLEXITY_LABELS = frozenset(tier.value for tier in TaskComplexity)


# --- Helper functions ---


def _complexity_label(raw: Any) -> str | None:
    """Known task-complexity label for `raw` (enum or string), else None."""
    label = str(getattr(raw, "value", raw) or "").strip().lower()
    return label if label in _COMPLEXITY_LABELS else None


def _step_complexity(step: StepAction, loop_state: LoopState | None) -> str | None:
    """Task complexity of `step`: its own, else the goal-level forced one."""
    label = _complexity_label(getattr(step, "task_complexity", None))
    if label is not None:
        return label
    routing = getattr(loop_state, "routing_classification", None)
    raw = (
        routing.get("task_complexity")
        if isinstance(routing, dict)
        else getattr(routing, "task_complexity", None)
    )
    return _complexity_label(raw)


def _is_ask_user_resume_payload(payload: Any) -> bool:
    """True when a clarification resume payload answers an ask_user interrupt.

    `build_clarification_resume_payload` shapes ask_user answers as
    ``{interrupt_id: {"answers": [...]}}`` and tool-approval decisions as
    ``{interrupt_id: {"decisions": [...]}}``.
    """
    if not isinstance(payload, dict):
        return False
    return any(isinstance(v, dict) and "answers" in v for v in payload.values())


def _arm_ask_user_resume_marker(
    graph_config: dict[str, Any], payload: dict[str, Any] | None
) -> dict[str, Any]:
    """Replace the ask_user resume marker on a step's shared `configurable`.

    The marker is one-shot: the previous one is always dropped before a new
    payload is considered, so a replay never leaves an armed marker behind for
    a later, genuinely new question on the same step.
    """
    configurable = graph_config.setdefault("configurable", {})
    configurable.pop(SOOTHE_ASK_USER_RESUME_KEY, None)
    if payload is not None and _is_ask_user_resume_payload(payload):
        configurable[SOOTHE_ASK_USER_RESUME_KEY] = AskUserResumeMarker()
    return configurable


def _build_resume_ticket(
    graph_config: dict[str, Any],
    *,
    step_id: str | None,
    step_description: str | None,
    step_start_perf: float | None,
) -> ResumeTicket:
    """Build the ticket a captured interrupt enqueues with.

    The queue entry must carry the thread_id + step identity the resume path
    needs to re-enter the CoreAgent on the same fork, plus the pre-interrupt
    elapsed time as owner metadata. One shape for every capture site —
    mid-stream `GraphInterrupt` and post-stream pending interrupts.
    """
    ticket = ResumeTicket()
    cfg_tid = graph_config.get("configurable", {}).get("thread_id", "")
    if cfg_tid:
        ticket.thread_id = cfg_tid
    if step_id:
        ticket.step_id = step_id
    if step_description:
        ticket.step_description = step_description
    if step_start_perf is not None:
        ticket.prior_duration_ms = int((time.perf_counter() - step_start_perf) * 1000)
    return ticket


def _stamp_retry_meta(
    record: StepExecutionRecord,
    *,
    attempt: int,
    prior_tool_calls: int,
    prior_duration_ms: int,
    recovered: bool,
) -> None:
    """Stamp retry-provenance metadata onto a terminal step record.

    Single shape for both retry terminals — the recovered path passes
    `recovered=record.success` (the final attempt decided it), the
    attempts-exhausted path passes False (the retries did not recover).
    """
    record.retry_attempt = attempt
    record.prior_attempts_tool_calls = prior_tool_calls
    record.prior_attempts_duration_ms = prior_duration_ms
    record.recovered_by_retry = recovered


def _log_residual_steps(
    decision: AgentDecision,
    *,
    local_done: set[str],
    failed_sticky: set[str],
) -> None:
    """Emit a warning when dependency execution stopped with steps never started.

    Typical causes: unsatisfied or mistyped dependency ids, cycles, or steps blocked behind
    failures (failed step ids are not in `local_done` but are excluded from `never_started`).
    """
    never_started = [
        s for s in decision.steps if s.id not in local_done and s.id not in failed_sticky
    ]
    if not never_started:
        return
    details: list[str] = []
    for s in never_started:
        deps = s.dependencies or []
        unresolved = [x for x in deps if x not in local_done]
        details.append(f"id={s.id!r} unresolved_dependencies={unresolved!r}")
    logger.warning(
        "[Execute] dependency mode finished with %d/%d step(s) never started: %s",
        len(never_started),
        len(decision.steps),
        "; ".join(details),
    )


def _graph_recursion_warning_text(error: Exception) -> str:
    """Return user-facing warning text for recoverable graph recursion stops."""
    detail = str(error).strip() or "Graph recursion limit reached"
    return (
        "Step reached the execution recursion limit and was treated as recoverable. "
        f"Details: {detail}"
    )


def _merge_int_metrics(
    base: dict[str, int],
    incoming: dict[str, int],
) -> dict[str, int]:
    """Merge integer metric counters by summation."""
    if not incoming:
        return dict(base)
    merged = dict(base)
    for key, value in incoming.items():
        merged[key] = int(merged.get(key, 0)) + int(value)
    return merged


def _extract_interrupts_from_graph_interrupt(exc: GraphInterrupt) -> tuple[Interrupt, ...]:
    """Extract `Interrupt` objects from a `GraphInterrupt` exception.

    `GraphInterrupt.args[0]` is a tuple of `Interrupt` — the interrupt
    is NOT reliably in graph state afterward (the exception path consumes it).
    """
    if not exc.args:
        return ()
    raw = exc.args[0]
    if isinstance(raw, Interrupt):
        return (raw,)
    if isinstance(raw, (list, tuple)):
        return tuple(i for i in raw if isinstance(i, Interrupt))
    return ()


def _dispatch_retry_stream_event(
    step_id: str,
    attempt: int,
    max_attempts: int,
    idle_seconds: float,
) -> StreamEvent:
    """Build the wire event announcing an in-stream dispatch retry."""
    return (
        (),
        "custom",
        {
            "type": STEP_DISPATCH_RETRY_EVENT,
            "step_id": step_id,
            "attempt": attempt,
            "max_attempts": max_attempts,
            "idle_seconds": idle_seconds,
        },
    )


def _capture_interrupts(
    interrupts: tuple[Interrupt, ...],
    detector: ClarificationDetector,
    capture: RelayInbox,
    loop_state_view: LoopStateView,
    origin_node: ClarificationOrigin,
    *,
    resume_ticket: ResumeTicket | None = None,
    step_id: str | None = None,
    prior_history: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Capture ask_user / tool_approval interrupts into the relay queue.

    Every interrupt enters the queue — none are dropped. The originating
    step halts and resumes via `Command(resume=...)` when its entry reaches
    the head. Exception: an execute-origin ask whose questions were already
    answered in this goal run is not re-asked — the prior answer is returned
    as an auto-resume payload, so the operator is never asked the same
    question twice.

    Returns `(captured, already_answered_resume)`.
    """
    captured = False
    already_answered_resume: dict[str, Any] = {}
    for interrupt_obj in interrupts:
        value = interrupt_obj.value
        iid = getattr(interrupt_obj, "id", None) or str(id(interrupt_obj))
        request = detector.detect(
            value,
            interrupt_id=iid,
            loop_state=loop_state_view,
            origin_node=origin_node,
        )
        if request is not None:
            if request.origin_node == ORIGIN_EXECUTE:
                prior_answers = prior_answers_for_questions(request.questions, prior_history)
                if prior_answers is not None:
                    logger.info(
                        "[executor] execute-origin ask already answered; "
                        "replaying prior answer(s) instead of re-asking "
                        "(interrupt=%s, questions=%d)",
                        iid,
                        len(request.questions),
                    )
                    already_answered_resume[iid] = {"answers": prior_answers}
                    continue
            if request.origin_node == ORIGIN_TOOL_APPROVAL:
                logger.info("[executor] captured tool_approval interrupt id=%s", iid)
            ticket = resume_ticket or ResumeTicket()
            capture.enqueue(
                request,
                resume_ticket=ticket,
                step_id=step_id,
                goal_id=loop_state_view.goal_id,
            )
            captured = True
        elif is_clarification_interrupt_payload(value):
            # A recognized shape that failed to parse (e.g. empty questions) —
            # surface it the same way the prior per-shape branching did.
            logger.warning("[executor] uncapturable interrupt id=%s; stopping", iid)
    return captured, already_answered_resume


class Executor:
    """Execute phase: Execute steps via CoreAgent.

    This component handles step execution with two modes:
    - parallel: Execute ready steps with isolated per-step CoreAgent runs (chunked by
      `max_parallel_steps`)
    - dependency: Execute steps respecting dependency DAG (chunked parallel waves)

    Events from CoreAgent are propagated through for upstream consumption.
    """

    def __init__(
        self,
        core_agent: CoreAgentProtocol,
        *,
        checkpointer: Any | None = None,
        max_parallel_steps: int = 16,
        config: SootheConfig | None = None,
        loop_id: str | None = None,
        clarification_detector: ClarificationDetector | None = None,
        clarification_capture: RelayInbox | None = None,
        clarification_loop_state_view: LoopStateView | None = None,
        # IG-846: one routing object instead of three parallel resume params —
        # the consumed answer belongs to its ticket's owner step only, and
        # steps with an unanswered ticket stay out of dispatch.
        resume_routing: StepResumeRouting | None = None,
        context_engine: Any | None = None,  # RFC-624 Phase 4
        step_brief_hydrator: Any | None = None,
        checkpoint: Any | None = None,
        goal_trace: Any | None = None,
        fast_model: Any | None = None,
        interaction_mode: str | None = None,
        clarification_mode: str | None = None,
        human_attached: bool = False,
        interaction_mode_provider: Callable[[], str | None] | None = None,
        pause_executions_by_step: Mapping[str, Sequence[Any]] | None = None,
        clarification_history_provider: Callable[[], list[Any] | None] | None = None,
    ) -> None:
        """Initialize the Execute phase.

        Args:
            core_agent: CoreAgent for step execution.
            checkpointer: LangGraph checkpointer for thread fork inheritance.
            max_parallel_steps: Max concurrent steps per batch; `0` = unlimited.
            config: Soothe config for Act wave caps.
            loop_id: Loop identifier for Langfuse trace correlation.
            clarification_detector: Enables clarification relay when set with
                `clarification_capture` and `clarification_loop_state_view`.
            clarification_capture: Per-loop FIFO queue for `ask_user`/
                `tool_approval` requests.
            clarification_loop_state_view: Read-only loop state snapshot.
            resume_routing: Clarification-resume routing for the wave: the
                consumed answer's owner step (the only step that receives
                `Command(resume=...)`, the ask_user marker, and the
                interrupted-thread reuse) plus the dispatch-blocked step ids
                whose own ticket is still unanswered.
            context_engine: ContextEngine for dual-write ledger recording.
            step_brief_hydrator: `StepBriefHydrator` for between-wave
                dependent step brief expansion.
            checkpoint: Loop checkpoint snapshot.
            goal_trace: `GoalLoopTrace` for Langfuse.
            fast_model: Fast model for lightweight classification calls.
            interaction_mode: CoreAgent interaction mode
                (`agent`/`ask`/`plan`/`bypass`).
            clarification_mode: resolved clarification mode
                (`auto`/`manual`) propagated to the AutoModeMiddleware gate.
            human_attached: whether a human relay answers
                interrupts; gates safety escalation vs autopilot reject.
            interaction_mode_provider: Live-read callable returning the
                current `interaction_mode` from the runtime context. When
                set, each step thread reads the latest value (picking up
                hot-swapped bypass/ask/plan mid-wave) instead of the static
                snapshot captured at construction time.
            pause_executions_by_step: Pause-segment `StepExecution`
                snapshots keyed by step id, collected by the station from the
                CE StepDAG. The close assessment merges them so a step that
                paused on a clarification is judged on its accumulated work.
            clarification_history_provider: Live-read callable returning the
                clarification history channel. Execute-origin asks whose
                questions a human already answered in this goal run are
                answered from it instead of re-asking.
        """
        self.core_agent = core_agent
        self._checkpointer = checkpointer
        self._max_parallel_steps = max_parallel_steps
        self._config = config
        self._llm_stream_semaphore = self._build_llm_stream_semaphore()
        self._loop_id = loop_id
        self._clarification_detector = clarification_detector
        self._clarification_capture = clarification_capture
        self._clarification_loop_state_view = clarification_loop_state_view
        self._resume_routing = resume_routing or StepResumeRouting()
        self._context_engine = context_engine
        self._step_brief_hydrator = step_brief_hydrator
        self._checkpoint = checkpoint
        self._goal_trace = goal_trace
        self._fast_model = fast_model
        self._interaction_mode = interaction_mode
        self._interaction_mode_provider = interaction_mode_provider
        self._clarification_mode = clarification_mode
        self._human_attached = human_attached
        # RFC-904 / IG-751: proposals merge target. Steps bind step-scoped
        # sink lists into the decompose runtime and drain them here after
        # their stream ends, so parallel eval steps can never
        # cross-contaminate verdicts or proposals.
        self.decompose_proposals: list[Any] = []
        # IG-784: user-decision gates merge target, drained by reconcile to
        # route straight to await_clarification.
        self.coverage_clarifications: list[dict[str, Any]] = []
        # CoreAgent message ids per fork thread, seeded from the first
        # checkpoint read and refreshed from the post-stream graph state; the
        # pre-stream checkpoint read only happens on a thread's first dispatch.
        self._thread_message_ids: dict[str, frozenset[str]] = {}
        # IG-843: pause-segment snapshots per step id (station-collected from
        # the CE StepDAG at construction time). The close assessment merges
        # them so a clarification pause does not erase the paused segment's
        # work from the report (loop 9ed4).
        self._pause_executions_by_step: Mapping[str, Sequence[Any]] = (
            dict(pause_executions_by_step) if pause_executions_by_step else {}
        )
        # IG-843: live clarification-history read for the execute-origin
        # re-ask guard (the channel mutates during a wave via gate answers).
        self._clarification_history_provider = clarification_history_provider

    def _prior_clarification_history(self) -> list[Any] | None:
        """Current clarification history, or `None` when unavailable."""
        provider = self._clarification_history_provider
        if provider is None:
            return None
        try:
            return provider() or None
        except Exception:
            logger.debug("[executor] clarification history provider failed", exc_info=True)
            return None

    def _capture_for_stream(
        self,
        interrupts: tuple[Interrupt, ...],
        *,
        detector: ClarificationDetector,
        capture: RelayInbox,
        loop_state_view: LoopStateView,
        origin_node: ClarificationOrigin,
        ticket: ResumeTicket,
        step_id: str | None,
    ) -> tuple[bool, dict[str, Any]]:
        """Capture one stream's interrupts into the relay (single call shape).

        Thin wrapper over `_capture_interrupts` that injects the live
        clarification history, so the mid-stream and post-stream capture
        sites stay byte-identical in behavior.
        """
        return _capture_interrupts(
            interrupts,
            detector,
            capture,
            loop_state_view,
            origin_node,
            resume_ticket=ticket,
            step_id=step_id,
            prior_history=self._prior_clarification_history(),
        )

    def _step_has_pending_ticket(self, step_id: str | None) -> bool:
        """This step's own unanswered entry is queued in the inbox.

        Strictly per-step: only an entry owned by this step counts — a
        sibling's ticket at the shared head never does, otherwise sibling
        tickets park completed steps as zombies. This is the
        defense-in-depth behind the station's `blocked_step_ids` filter: a
        re-dispatched step whose own ticket is still queued parks on it
        instead of completing/failing.
        """
        capture = self._clarification_capture
        if capture is None:
            return False
        return capture.has_pending_ticket(step_id)

    def _execute_min_answer_chars(self) -> int:
        if self._config is None:
            return 20
        return max(0, int(self._config.agent.loop.execute_min_answer_chars))

    def _execute_deliverable_assess_mode(self) -> str:
        if self._config is None:
            return "auto"
        return str(self._config.agent.loop.execute_deliverable_assess)

    def _token_continuation_enabled(self) -> bool:
        """Whether max_tokens auto-continuation is enabled."""
        if self._config is None:
            return True
        return bool(self._config.agent.loop.token_continuation_enabled)

    def _emit_complete_stream_tool_updates(self) -> bool:
        """Whether complete-args wire updates bypass the redundancy filter.

        The filter drops them because the daemon batch re-carries the same
        kwargs; direct stream consumers without the daemon opt in here.
        """
        if self._config is None:
            return False
        return bool(self._config.agent.loop.output_streaming.emit_complete_stream_tool_updates)

    def _token_continuation_max(self) -> int:
        """Maximum continuation hops per Act-stream pass."""
        if self._config is None:
            return 5
        return max(0, int(self._config.agent.loop.token_continuation_max))

    def _token_continuation_min_delta(self) -> int:
        """Minimum output_tokens for a continuation to be worthwhile."""
        if self._config is None:
            return 500
        return max(1, int(self._config.agent.loop.token_continuation_min_delta))

    def _todo_continuation_max(self) -> int:
        """Maximum same-thread todo continuation turns per resume dispatch."""
        if self._config is None:
            return 8
        return max(0, int(self._config.agent.loop.todo_continuation_max))

    # Fire-and-forget PCE event (RFC-SLP-005); emit_pce_event never raises.
    def _emit_pce(
        self,
        kind: str,
        *,
        step: Any | None = None,
        step_id: str | None = None,
        **payload: Any,
    ) -> None:
        from soothe.sloop.pce.events import emit_pce_event

        emit_pce_event(
            self._loop_id,
            kind,
            step_id=step_id or getattr(step, "id", None),
            **payload,
        )

    # PCE tool milestone interval; 0 disables the milestone.
    def _pce_tool_interval(self) -> int:
        try:
            cfg = self._config.agent.loop.pce if self._config else None
            return int(getattr(cfg, "tool_call_interval", 0) or 0)
        except AttributeError:
            return 0

    @staticmethod
    def _detect_max_tokens_truncation(
        messages: list[BaseMessage],
    ) -> tuple[bool, int]:
        """Check whether the last AIMessage hit the max_tokens ceiling.

        Examines `response_metadata` (stop_reason / finish_reason) and
        `usage_metadata` (output_tokens) on the final AIMessage in the
        collected stream messages.

        Args:
            messages: Messages collected from `_collect_stream`.

        Returns:
            A tuple of (truncated, last_delta_tokens). `truncated` is True
            when the stop reason indicates max_tokens / length truncation.
            `last_delta_tokens` is the output_tokens from the final AIMessage
            (0 when unavailable).
        """
        ai_messages = [m for m in messages if isinstance(m, AIMessage)]
        if not ai_messages:
            return False, 0
        final_ai = ai_messages[-1]
        response_meta = getattr(final_ai, "response_metadata", {}) or {}
        stop_reason = str(response_meta.get("stop_reason") or "").lower()
        finish_reason = str(response_meta.get("finish_reason") or "").lower()
        # Provider variants: Anthropic uses stop_reason='max_tokens',
        # OpenAI uses finish_reason='length'. Some gateways surface
        # stop_reason='max_tokens' for both.
        truncated = stop_reason == "max_tokens" or finish_reason == "length"
        if not truncated:
            return False, 0
        usage_meta = getattr(final_ai, "usage_metadata", {}) or {}
        last_delta_tokens = int(usage_meta.get("output_tokens") or 0)
        return True, last_delta_tokens

    def _executor_langfuse_merge_for_stream(
        self, base: dict[str, Any], *, thread_id: str | None
    ) -> dict[str, Any]:
        """Merge Langfuse callback into RunnableConfig with execute-phase run name."""
        parent_runnable_config: dict[str, Any] | None = None
        try:
            from langgraph.config import get_config as _lg_get_config

            parent_runnable_config = _lg_get_config()
        except RuntimeError:
            parent_runnable_config = None

        if self._goal_trace is not None and getattr(self._goal_trace, "enabled", False):
            graph_config = self._goal_trace.execute_invoke_config(
                fork_thread_id=thread_id or "",
                configurable=base.get("configurable"),
                inherit_callbacks_from=parent_runnable_config,
            )
        elif self._config is None:
            return base
        else:
            from soothe_nano.observability.langfuse._merge import (
                merge_langfuse_runnable_config,
                pinned_trace_id_from_config,
            )

            from soothe.utils.observability.langfuse import (
                execute_step_langfuse_run_display_name,
            )

            tn = (self._config.observability.langfuse.trace_name or "").strip()
            run_name = execute_step_langfuse_run_display_name(tn or None)
            graph_config = merge_langfuse_runnable_config(
                base,
                self._config,
                session_id=thread_id,
                run_name=run_name,
                loop_id=self._loop_id,
                inherit_callbacks_from=parent_runnable_config,
                pinned_trace_id=pinned_trace_id_from_config(parent_runnable_config),
            )

        if parent_runnable_config is not None:
            from langchain_core.runnables.config import merge_configs

            from soothe.sloop.utils.graph_config import strip_parent_checkpoint_coordinates

            # The parent is the StrangeLoop graph's execute-node config, which
            # carries its own checkpoint coordinates (`checkpoint_ns` =
            # `execute:{task_id}`). Inheriting them makes the CoreAgent run
            # as a parent subgraph: its checkpoints — including interrupts —
            # land under the parent's task namespace instead of the fork
            # thread root, so `Command(resume=...)` cannot reach them and
            # approved tool calls never execute (IG-763). Keep the tracing
            # callbacks; drop the checkpoint coordinates.
            return strip_parent_checkpoint_coordinates(
                merge_configs(parent_runnable_config, graph_config)
            )
        return graph_config

    async def _thread_checkpoint_ids(self, fork_thread_id: str) -> frozenset[str]:
        """Collect CoreAgent message ids already present on a branch checkpoint.

        Per-thread results are cached: the checkpoint read only happens on a
        thread's first dispatch; later dispatches reuse the cache, which the
        post-stream graph-state read keeps fresh.
        """
        if getattr(self.core_agent, "can_read_graph_state", None) is not True:
            return frozenset()
        cached = self._thread_message_ids.get(fork_thread_id)
        if cached is not None:
            return cached
        from soothe.sloop.utils.ledger_message_dedup import (
            collect_core_agent_message_ids,
        )

        graph_state = await self._aget_graph_state(
            graph_config={"configurable": {"thread_id": fork_thread_id}},
        )
        values = getattr(graph_state, "values", None)
        if not graph_state or not isinstance(values, dict):
            return frozenset()
        ids = collect_core_agent_message_ids(list(values.get("messages") or []))
        self._thread_message_ids[fork_thread_id] = ids
        return ids

    async def _thread_todos(self, fork_thread_id: str) -> list[dict[str, Any]]:
        """Read the todo channel from a step thread's checkpoint."""
        if getattr(self.core_agent, "can_read_graph_state", None) is not True:
            return []
        graph_state = await self._aget_graph_state(
            graph_config={"configurable": {"thread_id": fork_thread_id}},
        )
        values = getattr(graph_state, "values", None)
        if not graph_state or not isinstance(values, dict):
            return []
        todos = values.get("todos")
        return list(todos) if isinstance(todos, list) else []

    async def _checkpoint_message_ids_for_dispatch(
        self, fork_thread_id: str, *, resume_invalidation: bool = False
    ) -> frozenset[str]:
        """Read checkpoint ids for one dispatch, honoring resume invalidation.

        Clarification resume re-enters a checkpoint that the graph runtime
        may have mutated externally (`Command(resume=...)` writes the
        answer message); the cached id set is dropped first so the read
        reflects the current state. Only the resume owner's dispatch passes
        `resume_invalidation=True`.
        """
        if resume_invalidation:
            self._thread_message_ids.pop(fork_thread_id, None)
        return await self._thread_checkpoint_ids(fork_thread_id)

    def _max_subagent_tasks_per_wave(self) -> int:
        """Configured cap on root-level `task` tool completions (0 = unlimited)."""
        if self._config is None:
            return 0
        return max(0, int(self._config.agent.loop.max_subagent_tasks_per_wave))

    def _max_tool_calls_per_step(
        self, step: StepAction, loop_state: LoopState | None = None
    ) -> int:
        """Tool-result cap for the next dispatch of `step` (0 = unlimited).

        Under `per_goal` scope the tier cap is spent across dispatches: what the
        step already consumed in this goal run is subtracted, so a re-dispatch
        cannot refill the budget. A re-dispatch always keeps at least one call
        so it can report rather than silently no-op.
        """
        complexity = _step_complexity(step, loop_state)
        tiers: dict[str, int] = DEFAULT_TOOL_CALL_BUDGET_BY_COMPLEXITY
        fallback = DEFAULT_MAX_TOOL_CALLS_PER_STEP
        if self._config is not None:
            loop_config = self._config.agent.loop
            configured = loop_config.tool_call_budget_by_complexity
            if isinstance(configured, dict):
                tiers = configured
            fallback = max(0, int(loop_config.max_tool_calls_per_step))
        cap = fallback
        if complexity is not None and complexity in tiers:
            cap = max(0, int(tiers[complexity]))
        if cap == 0 or loop_state is None or not self._budget_is_cumulative():
            return cap
        spent = loop_state.step_tool_calls_spent.get(step.id, 0)
        return max(1, cap - spent)

    def _budget_is_cumulative(self) -> bool:
        """Whether the per-step tool budget is spent across dispatches."""
        if self._config is None:
            return True
        scope = getattr(self._config.agent.loop, "tool_budget_scope", DEFAULT_TOOL_BUDGET_SCOPE)
        return str(scope).strip().lower() != "per_dispatch"

    def _tool_budget_counts_subgraph(self) -> bool:
        """Whether subgraph tool calls draw down the per-step tool budget."""
        if self._config is None:
            return True
        return bool(
            getattr(
                self._config.agent.loop,
                "tool_budget_count_subgraph",
                True,
            )
        )

    def _dispatch_idle_seconds(self) -> float:
        """Deadlock detector: max inactivity when no root tool is pending."""
        if self._config is None:
            return 0.0
        return max(0.0, float(self._config.agent.loop.dispatch_idle_seconds))

    _DISPATCH_BACKOFF_FACTOR = 1.25
    """Default per-retry idle deadline multiplier when config omits a value.

    Values > 1.0 extend the deadline on each retry, giving the LLM more time
    to recover from transient stalls (network jitter, provider queueing) on
    subsequent attempts — the right behavior for long-running goal execution
    where auto-recovery is preferable to fast failure. Override via
    ``agent.loop.dispatch_idle_backoff_factor``.
    """

    _DISPATCH_BACKOFF_CAP_SECONDS = 600.0
    """Default ceiling on the extended idle deadline when config omits a value.

    Caps the growth from the backoff factor so a misbehaving provider cannot
    stall a step indefinitely. Override via
    ``agent.loop.dispatch_idle_backoff_cap_seconds``.
    """

    def _dispatch_backoff_factor(self) -> float:
        """Configured per-retry idle-deadline multiplier (falls back to default)."""
        if self._config is None:
            return self._DISPATCH_BACKOFF_FACTOR
        return float(self._config.agent.loop.dispatch_idle_backoff_factor)

    def _idle_deadline_cap(self) -> float:
        """Configured ceiling on the extended idle deadline (falls back to default)."""
        if self._config is None:
            return self._DISPATCH_BACKOFF_CAP_SECONDS
        return float(self._config.agent.loop.dispatch_idle_backoff_cap_seconds)

    def _idle_deadline(self, attempt: int) -> float:
        """Idle deadline for a dispatch attempt, with progressive extension.

        Attempt 0 uses the full base; subsequent attempts extend the deadline
        by the configured backoff factor per retry, capped at the configured
        ceiling. This gives the LLM progressively more time on each retry to
        recover from transient stalls (network jitter, provider queueing,
        cold-start latency), favoring auto-recovery over fast failure for
        long-running goal execution.
        """
        base = self._dispatch_idle_seconds()
        if base <= 0 or attempt <= 0:
            return base
        scaled = base * (self._dispatch_backoff_factor() ** attempt)
        return min(self._idle_deadline_cap(), scaled)

    def _execute_action_retry_max(self) -> int:
        if self._config is None:
            return 1
        return max(0, int(self._config.agent.loop.execute_action_retry_max))

    def _dispatch_retry_max(self) -> int:
        """Max retries when dispatch_idle_seconds fires (0 = no retry)."""
        if self._config is None:
            return 0
        return max(0, int(self._config.agent.loop.dispatch_retry_max))

    # ------------------------------------------------------------------
    # Circuit breakers for re-dispatch and consecutive empty completions
    # ------------------------------------------------------------------

    _REDISPATCH_DEFAULT = 3
    """Default max dispatches per step before the circuit breaker trips."""

    _EMPTY_COMPLETION_DEFAULT = 3
    """Default max consecutive empty completions before force-failing a step."""

    _EMPTY_OUTPUT_MIN_CHARS = 50
    """Minimum output chars to count as 'meaningful' for the empty-completion watchdog."""

    def _max_redispatch(self) -> int:
        """Max times a step may be dispatched before the circuit breaker trips."""
        if self._config is None:
            return self._REDISPATCH_DEFAULT
        return max(
            1,
            int(
                getattr(
                    self._config.agent.loop, "max_redispatch_per_step", self._REDISPATCH_DEFAULT
                )
            ),
        )

    def _trip_redispatch_breaker(
        self, ready: list[StepAction], state: LoopState
    ) -> list[StepAction]:
        """Count dispatches and return the steps whose breaker tripped.

        Only unproductive dispatches accumulate: a successful dispatch, or a
        pause that made tool progress, resets the count — an approval round-trip
        is a hand-off to the user, not a retry.
        """
        max_redispatch = self._max_redispatch()
        tripped: list[StepAction] = []
        for s in ready:
            count = state.step_dispatch_counts.get(s.id, 0) + 1
            state.step_dispatch_counts[s.id] = count
            if count <= max_redispatch:
                continue
            prior_mode = state.step_failure_modes.get(s.id)
            guided_done = state.step_guided_retry_done.get(s.id, False)
            if prior_mode is not None and not guided_done:
                state.step_guided_retry_messages[s.id] = self._guided_retry_message(s, prior_mode)
                state.step_guided_retry_done[s.id] = True
                # One more dispatch with guidance injected at step entry.
                state.step_dispatch_counts[s.id] = 1
                logger.warning(
                    "[Execute] step %s stalled deterministically "
                    "(mode=%s); injecting guided retry instead of "
                    "tripping circuit breaker",
                    s.id,
                    prior_mode,
                )
                continue
            logger.error(
                "[Execute] step %s re-dispatched %d times without "
                "completion; tripping circuit breaker (max=%d, mode=%s)",
                s.id,
                count - 1,
                max_redispatch,
                state.step_failure_modes.get(s.id, "unknown"),
            )
            tripped.append(s)
        return tripped

    def _max_consecutive_empty(self) -> int:
        """Max consecutive empty completions before force-failing a step."""
        if self._config is None:
            return self._EMPTY_COMPLETION_DEFAULT
        return max(
            1,
            int(
                getattr(
                    self._config.agent.loop,
                    "max_consecutive_empty_completions",
                    self._EMPTY_COMPLETION_DEFAULT,
                )
            ),
        )

    # ------------------------------------------------------------------
    # Progress-aware circuit breaker helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _guided_retry_message(step: StepAction, failure_mode: str) -> str:
        """Steer the model off a stuck approach before the breaker trips."""
        # rm -rf blocked → steer toward filesystem tools.
        if failure_mode.startswith("recoverable:") and "rm" in failure_mode.lower():
            return (
                "Your previous `rm -rf` shell command was blocked by the safety "
                "rule and will be blocked again on retry. Use the `delete` tool "
                "(per-file) or `edit_file` to remove or rewrite the target files "
                "instead. Do not re-issue `rm -rf`. Continue the step's work."
            )
        if "safety" in failure_mode.lower() or "blocked by security" in failure_mode.lower():
            return (
                "Your previous tool call was blocked by a deterministic safety "
                "rule and retrying the identical call will be blocked again. "
                "Use an alternative tool or approach to accomplish the same goal. "
                "Continue the step's work."
            )
        # Empty-completion stalls: nudge toward producing output / tool calls.
        if failure_mode == "empty":
            return (
                "The previous dispatch produced no tool calls and no meaningful "
                "output. Re-attempt this step: use the available tools to make "
                f"progress on '{step.description or step.id}'. Do not repeat "
                "the no-op output."
            )
        # Generic deterministic stall.
        return (
            f"The previous dispatch of this step stalled with: {failure_mode}. "
            "Take a different approach to complete the step. Do not repeat the "
            "action that caused the stall."
        )

    async def _aget_graph_state(
        self,
        *,
        graph_config: dict[str, Any],
        execution_scope: bool = False,
    ) -> Any:
        reader = getattr(self.core_agent, "read_runtime_state", None)
        # Guard against loose mocks where any attribute appears callable.
        if callable(reader) and hasattr(type(self.core_agent), "read_runtime_state"):
            return await reader(config=graph_config, execution_scope=execution_scope)
        if execution_scope:
            execution_reader = getattr(self.core_agent, "execution_aget_state", None)
            if callable(execution_reader) and hasattr(
                type(self.core_agent), "execution_aget_state"
            ):
                return await execution_reader(config=graph_config)
        return await self.core_agent.aget_state(config=graph_config)

    def _open_stream(
        self,
        stream_input: dict[str, Any] | Command,
        *,
        graph_config: dict[str, Any],
    ) -> Any:
        stream_method = getattr(self.core_agent, "execute_stream", None)
        # Guard against loose mocks where any attribute appears callable.
        if callable(stream_method) and hasattr(type(self.core_agent), "execute_stream"):
            return stream_method(
                stream_input,
                config=graph_config,
                stream_mode=["messages", "custom"],
                subgraphs=True,
            )
        return self.core_agent.execution_astream(
            stream_input,
            config=graph_config,
            stream_mode=["messages", "custom"],
            subgraphs=True,
            # Honored only when the graph has a checkpointer; CoreAgent omits
            # the kwarg on the ephemeral twin to avoid a LangGraph UserWarning.
            durability="exit",
        )

    @staticmethod
    async def _maybe_aclose_act_stream(stream: Any, *, reason: str) -> None:
        """Close the graph stream when Act consumption stops early."""
        aclose = getattr(stream, "aclose", None)
        if aclose is None:
            return
        try:
            await aclose()
            logger.debug("Closed Act stream early (%s)", reason)
        except Exception:  # noqa: BLE001
            logger.debug("Act stream aclose failed", exc_info=True)

    @staticmethod
    def _build_outcome(
        *,
        outcomes: list[ToolOutcome],
        output: str,
        hit_tool_budget: bool,
        hit_identical_repeat: bool = False,
        step_id: str | None = None,
        fallback_tool_name: str = "unknown",
    ) -> dict[str, Any]:
        """Merge streamed tool outcomes and text into one StepExecutionRecord outcome dict."""
        from soothe.sloop.eval.outcome_preview import BOOKKEEPING_TOOL_NAMES

        if outcomes:
            primary: dict[str, Any] = outcomes[-1].to_dict()
            if len(outcomes) > 1:
                primary["tools_completed"] = len(outcomes)
            # IG-845: when the stream's final tool is bookkeeping
            # (`write_todos`), record the last real action outcome so coverage
            # evidence is not reduced to a todo rewrite.
            if primary.get("tool_name") in BOOKKEEPING_TOOL_NAMES:
                for outcome in reversed(outcomes[:-1]):
                    action = outcome.to_dict()
                    if action.get("tool_name") in BOOKKEEPING_TOOL_NAMES:
                        continue
                    primary["last_action_tool"] = {
                        "tool_name": action.get("tool_name"),
                        "type": action.get("type"),
                        "has_error": bool(action.get("has_error")),
                        "success_indicators": dict(action.get("success_indicators") or {}),
                        "entities": list(action.get("entities") or [])[:5],
                    }
                    break
        else:
            primary = {
                "type": "generic",
                "tool_name": fallback_tool_name,
                "tool_call_id": f"step_{step_id}" if step_id else "",
                "success_indicators": {},
                "entities": [],
                "size_bytes": len(output.encode("utf-8")) if output else 0,
            }
        # IG-845: aggregate structural landed evidence across the whole stream
        # (successful file edits + last code_exec verification summary).
        files_changed: list[str] = []
        file_writes = 0
        verification: dict[str, Any] | None = None
        for outcome in outcomes:
            data = outcome.to_dict()
            outcome_type = data.get("type")
            has_error = bool(data.get("has_error"))
            indicators = data.get("success_indicators") or {}
            if not isinstance(indicators, dict):
                indicators = {}
            if outcome_type == "file_write" and not has_error:
                entities = [str(e) for e in (data.get("entities") or []) if e]
                for entity in entities:
                    if entity not in files_changed and len(files_changed) < 5:
                        files_changed.append(entity)
                try:
                    written_count = int(indicators.get("files_written") or 0)
                except (TypeError, ValueError):
                    written_count = 0
                if written_count or indicators.get("written") or entities:
                    file_writes += max(1, written_count)
            elif outcome_type == "code_exec":
                verification = {
                    "tool_name": str(data.get("tool_name") or ""),
                    "exit_code": indicators.get("exit_code"),
                    "has_error": has_error or bool(indicators.get("has_error")),
                }
        landed: dict[str, Any] = {}
        if file_writes or files_changed:
            landed["file_writes"] = file_writes
            landed["files_changed"] = files_changed
        if verification is not None:
            landed["verification"] = verification
        if landed:
            primary["landed_evidence"] = landed
        if output.strip():
            primary["output_summary"] = create_output_summary(output)
            stripped = output.strip()
            cap = PLANNER_OUTCOME_PREVIEW_CAP
            primary["wave_join_preview"] = stripped[:cap] + ("…" if len(stripped) > cap else "")
        if hit_tool_budget:
            primary["tool_budget_exhausted"] = True
            primary["tools_completed"] = primary.get("tools_completed") or len(outcomes)
        if hit_identical_repeat:
            primary["identical_repeat_breaker"] = True
        return primary

    def _step_brief_hydration_enabled(self) -> bool:
        if self._config is None:
            return True
        return bool(self._config.agent.loop.step_brief_hydration_enabled)

    async def _hydrate_dependents(
        self,
        steps: list[StepAction],
        state: LoopState,
        decision: AgentDecision,
    ) -> None:
        """Expand vague dependent-step briefs using predecessor evidence (P2).

        When Slice B will project predecessor execute Human/AI pairs, skip
        embedding that evidence into `full_description` (avoids duplicating
        the same findings in EXECUTION TASK and the ledger replay).
        """
        if not self._step_brief_hydration_enabled():
            return
        from soothe.sloop.engine.execute.step_predecessor_context import (
            has_predecessor_rows,
        )

        for step in steps:
            if not step_needs_brief_hydration(step):
                continue
            if has_predecessor_rows(state.loop_messages, step, decision):
                logger.info(
                    "[Execute] skip brief evidence embed for step %s; "
                    "predecessor ledger projects as Slice B",
                    step.id,
                )
                continue
            evidence = build_prior_step_evidence(step, decision, state)
            if not evidence.strip():
                continue
            if self._step_brief_hydrator is not None:
                hydrated = await self._step_brief_hydrator.hydrate(
                    step,
                    predecessor_evidence=evidence,
                    goal=resolve_planning_goal(state),
                )
            else:
                from soothe.sloop.engine.execute.step_predecessor_context import (
                    template_hydrate_step_brief,
                )

                hydrated = template_hydrate_step_brief(
                    step,
                    evidence,
                )
            step.full_description = hydrated.strip()
            logger.info(
                "[Execute] hydrated step %s brief (%d chars)",
                step.id,
                len(step.full_description or ""),
            )

    def _compose_execute_step_envelope(
        self,
        step: StepAction,
        *,
        loop_state: LoopState | None,
        cross_goal_projected: bool = False,
        predecessor_projected: bool = False,
    ) -> str:
        """Build the execute-step user envelope (task + hints; ledger slices projected separately)."""
        if step.kind == "eval":
            return step.full_description or step.description
        from soothe.prompts.user_message import UserMessageBuilder

        has_predecessor_ledger = bool(step.dependencies) or predecessor_projected
        prior_steps = ""
        if (
            loop_state is not None
            and loop_state.current_decision is not None
            and has_predecessor_ledger
            and not predecessor_projected
        ):
            prior_steps = prior_steps_block(
                step,
                loop_state.current_decision,
                loop_state,
                evidence_in_ledger=False,
            )

        has_prior_completion_in_ledger = bool(
            loop_state is not None and ledger_goal_completion_text(loop_state.loop_messages).strip()
        )
        step_goal_text = step.full_description or step.description
        if (
            loop_state is not None
            and getattr(loop_state, "continue_loop", False)
            and loop_state.iteration == 0
            and (cross_goal_projected or has_prior_completion_in_ledger)
        ):
            envelope_body = build_continuation_execution_hints(
                has_prior_goal_completion=True,
            )
        else:
            task_complexity = getattr(step, "task_complexity", None) or "simple"
            envelope_body = dependent_hints(
                step,
                has_predecessor_evidence=has_predecessor_ledger,
                expected_output=step.expected_output,
                task_complexity=task_complexity,
            )
        # Read the state fields directly (no disk reload): after DISPATCH
        # grounds the body onto the root description it clears the body and
        # keeps the path, so sub-step envelopes carry a compact path-only
        # reference instead of re-injecting the full plan.
        approved_md = (getattr(loop_state, "approved_plan_markdown", None) or "").strip() or None
        approved_path = (getattr(loop_state, "approved_plan_path", None) or "").strip() or None
        return UserMessageBuilder().build_execute_step_message(
            step_goal_text,
            step_id=step.id,
            short_description=step.description,
            expected_output=envelope_body.expected_output,
            instructions=envelope_body.instructions,
            prior_steps=prior_steps or None,
            skill_context=loop_state.skill_context if loop_state else None,
            approved_plan_path=approved_path,
            approved_plan_markdown=approved_md,
        )

    async def _pending_interrupts(
        self,
        graph_config: dict[str, Any],
        *,
        detector: ClarificationDetector | None,
        capture: RelayInbox | None,
        loop_state_view: LoopStateView | None,
        origin_node: ClarificationOrigin,
        step_id: str | None = None,
        step_description: str | None = None,
        step_start_perf: float | None = None,
    ) -> _PendingInterruptFetch:
        """Read pending LangGraph interrupts from `aget_state` after a stream ends.

        Avoid `stream_mode` `updates` during execute streaming — each update
        carries a full graph state snapshot (~400 MiB during subgraph tool streaming).

        Returns:
            Pending interrupt payload and flags for resume / clarification capture.
        """
        pending_interrupts: dict[str, Any] = {}
        interrupt_occurred = False
        captured_clarification = False
        uncapturable_ask_user = False
        already_answered_resume: dict[str, Any] | None = None
        clarification_enabled = (
            detector is not None and capture is not None and loop_state_view is not None
        )
        if getattr(self.core_agent, "can_read_graph_state", True) is False:
            return _PendingInterruptFetch()

        graph_state = await self._aget_graph_state(
            graph_config=graph_config,
            execution_scope=True,
        )
        if graph_state is None:
            return _PendingInterruptFetch()

        interrupts: tuple[Interrupt, ...] = ()
        if graph_state is not None:
            raw = getattr(graph_state, "interrupts", None)
            if isinstance(raw, (list, tuple)):
                interrupts = tuple(raw)
            else:
                tasks = getattr(graph_state, "tasks", None)
                collected: list[Interrupt] = []
                if isinstance(tasks, (list, tuple)):
                    for task in tasks:
                        task_interrupts = getattr(task, "interrupts", None)
                        if not isinstance(task_interrupts, (list, tuple)):
                            continue
                        for interrupt_obj in task_interrupts:
                            collected.append(interrupt_obj)
                interrupts = tuple(collected)

        for interrupt_obj in interrupts:
            value = interrupt_obj.value
            if clarification_enabled and is_clarification_interrupt_payload(value):
                # One ticket shape for every capture site; the entry carries
                # the thread_id + step identity the resume path re-enters on.
                ticket = _build_resume_ticket(
                    graph_config,
                    step_id=step_id,
                    step_description=step_description,
                    step_start_perf=step_start_perf,
                )
                _captured, _auto_resume = self._capture_for_stream(
                    (interrupt_obj,),
                    detector=detector,  # type: ignore[arg-type]
                    capture=capture,  # type: ignore[arg-type]
                    loop_state_view=loop_state_view,  # type: ignore[arg-type]
                    origin_node=origin_node,
                    ticket=ticket,
                    step_id=step_id,
                )
                if _auto_resume:
                    if already_answered_resume is None:
                        already_answered_resume = {}
                    already_answered_resume.update(_auto_resume)
                    continue
                # IG-846: classify on THIS stream's capture result — a
                # sibling's ticket at the shared inbox head must not pause
                # this step (loop 7e4b: completed siblings turned into zombie
                # `active` steps because the head belonged to another step).
                if _captured:
                    captured_clarification = True
                else:
                    uncapturable_ask_user = True
                continue
            pending_interrupts[interrupt_obj.id] = value
            interrupt_occurred = True
        return _PendingInterruptFetch(
            pending_interrupts=pending_interrupts,
            interrupt_occurred=interrupt_occurred,
            captured_clarification=captured_clarification,
            uncapturable_ask_user=uncapturable_ask_user,
            already_answered_resume=already_answered_resume,
        )

    async def _resumable_stream(
        self,
        stream_input: dict[str, Any] | Command,
        graph_config: dict[str, Any],
        *,
        detector: ClarificationDetector | None = None,
        capture: RelayInbox | None = None,
        loop_state_view: LoopStateView | None = None,
        origin_node: ClarificationOrigin = ORIGIN_EXECUTE,
        resume_answer_payload: dict[str, Any] | None = None,
        step_id: str | None = None,  # for heartbeat correlation + capture
        step_description: str | None = None,  # captured for resume identity
        step_start_perf: float | None = None,  # perf_counter baseline for prior_duration_ms
        dispatch_attempt: int = 0,  # 0-based retry index for progressive backoff
        capture_state: _StepCaptureState | None = None,
        todo_continuation: TodoContinuation | None = None,
    ) -> AsyncGenerator[Any, None]:
        """Run `CoreAgent.astream` with interrupt capture and resume.

        Captures `ask_user` / `action_requests` (tool-approval) interrupts
        into `capture` and returns early so StrangeLoop can route to
        `await_clarification`.  When `resume_answer_payload` is set, the
        first call uses it as `Command(resume=...)` to re-enter after a prior
        clarification was answered.  Yields heartbeat sentinels during long
        waits.  `step_start_perf` accumulates pre-interrupt elapsed time onto
        `resume_ticket.prior_duration_ms`.  `dispatch_attempt` drives
        progressive idle-deadline backoff across retries.  `capture_state`
        records whether THIS stream captured a clarification for its own
        step — the caller classifies the step on it, never on the shared
        inbox head. `todo_continuation` injects a same-thread turn when a
        resume answer lands on a step with unfinished todos.
        """
        interrupt_iterations = 0
        current_input: dict[str, Any] | Command = (
            Command(resume=resume_answer_payload)
            if resume_answer_payload is not None
            else stream_input
        )
        # The step's `configurable` is shared across resume streams, so the
        # marker is replaced before each stream and cleared on exit — a stale
        # marker would auto-answer a later, genuinely new question on the step.
        # (The payload itself is owner-scoped by the caller: `_run_step` passes
        # it only for the consumed ticket's owner step, so no one-shot clear of
        # a shared Executor attribute is needed.)
        configurable = _arm_ask_user_resume_marker(graph_config, resume_answer_payload)
        clarification_enabled = (
            detector is not None and capture is not None and loop_state_view is not None
        )
        try:
            while True:
                chunk_iter = self._open_stream(
                    current_input,
                    graph_config=graph_config,
                )
                # LLM timeout: LLMRateLimitMiddleware. Dispatch watchdog: idle timer
                # (root pending-tool set; nested msgs are progress only).
                # Progressive backoff: later retries use a shorter idle deadline.
                chunk_reader = GraphStreamChunkReader(
                    chunk_iter,
                    step_id=step_id,
                    idle_timeout=self._idle_deadline(dispatch_attempt),
                )
                try:
                    while True:
                        try:
                            chunk = await chunk_reader.read_next()
                        except StopAsyncIteration:
                            break
                        except asyncio.CancelledError:
                            raise

                        # Forward heartbeat as a raw LangGraph custom chunk so
                        # `_collect_stream` can wrap and fan it out once.
                        if chunk is _STREAM_HEARTBEAT_SENTINEL:
                            yield (
                                (),
                                "custom",
                                {"type": STEP_HEARTBEAT_EVENT, "step_id": step_id},
                            )
                            continue

                        if isinstance(chunk, tuple) and len(chunk) == _TUPLE_LEN:
                            _namespace, mode, data = chunk
                            if mode == "updates":
                                # `updates` frames carry no per-step payload
                                # this stream consumes; drop them.
                                continue
                        yield chunk
                except asyncio.CancelledError:
                    raise
                except GraphInterrupt as exc:
                    # `interrupt()` and `HumanInTheLoopMiddleware` raise
                    # `GraphInterrupt` mid-stream. The interrupt objects are on
                    # `exc.args[0]`, NOT in graph state. Capture them directly.
                    logger.info("[executor] GraphInterrupt during stream (step=%s)", step_id)
                    auto_resume: dict[str, Any] = {}
                    _captured = False
                    ticket: ResumeTicket | None = None
                    if clarification_enabled:
                        # One ticket shape for every capture site; the entry
                        # carries the thread_id + step identity the resume
                        # path re-enters on.
                        ticket = _build_resume_ticket(
                            graph_config,
                            step_id=step_id,
                            step_description=step_description,
                            step_start_perf=step_start_perf,
                        )
                        _captured, auto_resume = self._capture_for_stream(
                            _extract_interrupts_from_graph_interrupt(exc),
                            detector=detector,  # type: ignore[arg-type]
                            capture=capture,  # type: ignore[arg-type]
                            loop_state_view=loop_state_view,  # type: ignore[arg-type]
                            origin_node=origin_node,
                            ticket=ticket,
                            step_id=step_id,
                        )
                    # IG-843: an execute-origin ask already answered in this goal
                    # run replays the prior answer instead of halting for the
                    # relay — the step never parks and the user is not re-asked.
                    if auto_resume:
                        interrupt_iterations += 1
                        if interrupt_iterations > _MAX_INTERRUPT_ITERATIONS:
                            logger.warning(
                                "CoreAgent interrupt resume: exceeded iteration limit (%d); "
                                "stopping stream",
                                _MAX_INTERRUPT_ITERATIONS,
                            )
                            return
                        current_input = Command(resume=auto_resume)
                        _arm_ask_user_resume_marker(graph_config, auto_resume)
                        continue
                    # IG-846: the step halts only when THIS stream captured a
                    # clarification for its own step — a sibling's ticket at
                    # the shared inbox head must not halt this stream.
                    if _captured:
                        if capture_state is not None:
                            capture_state.captured_for_step = True
                        logger.info(
                            "[executor] stored resume thread_id=%s for step %s",
                            (ticket.thread_id or "?")[:24] if ticket is not None else "?",
                            step_id,
                        )
                        return
                finally:
                    await chunk_reader.cancel()

                fetch = await self._pending_interrupts(
                    graph_config,
                    detector=detector,
                    capture=capture,
                    loop_state_view=loop_state_view,
                    origin_node=origin_node,
                    step_id=step_id,
                    step_description=step_description,
                    step_start_perf=step_start_perf,
                )
                if fetch.already_answered_resume:
                    # IG-843: replay the prior answer for an already-answered ask
                    # instead of halting for the relay.
                    interrupt_iterations += 1
                    if interrupt_iterations > _MAX_INTERRUPT_ITERATIONS:
                        logger.warning(
                            "CoreAgent interrupt resume: exceeded iteration limit (%d); "
                            "stopping stream",
                            _MAX_INTERRUPT_ITERATIONS,
                        )
                        return
                    current_input = Command(resume=fetch.already_answered_resume)
                    _arm_ask_user_resume_marker(graph_config, fetch.already_answered_resume)
                    continue
                if fetch.captured_clarification:
                    # IG-846: per-step capture — this stream captured a
                    # clarification for its own step id.
                    if capture_state is not None:
                        capture_state.captured_for_step = True
                    return
                if fetch.uncapturable_ask_user:
                    logger.error(
                        "[executor] uncapturable ask_user; ending CoreAgent stream without "
                        "auto-resume (step_id=%s)",
                        step_id,
                    )
                    return

                if not fetch.interrupt_occurred:
                    if todo_continuation is not None and _is_ask_user_resume_payload(
                        resume_answer_payload
                    ):
                        next_input = await todo_continuation.next_input()
                        if next_input is not None:
                            _arm_ask_user_resume_marker(graph_config, None)
                            logger.info(
                                "[executor] todo continuation hop %d for step %s",
                                todo_continuation.hops,
                                step_id,
                            )
                            current_input = next_input
                            continue
                    return

                interrupt_iterations += 1
                if interrupt_iterations > _MAX_INTERRUPT_ITERATIONS:
                    logger.warning(
                        "CoreAgent interrupt resume: exceeded iteration limit (%d); stopping stream",
                        _MAX_INTERRUPT_ITERATIONS,
                    )
                    return

                resume_payload = build_auto_resume_payload(fetch.pending_interrupts)
                current_input = Command(resume=resume_payload)
        finally:
            configurable.pop(SOOTHE_ASK_USER_RESUME_KEY, None)

    @staticmethod
    def _execute_graph_input(
        messages: list[Any],
        *,
        routing_classification: Any | None = None,
        workspace: str | None = None,
        continue_loop_mode: bool = False,
        synthesis_scenario: str | None = None,
        skill_activation: dict[str, Any] | None = None,
        mcp_state: dict[str, Any] | None = None,
        tool_activation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build LangGraph input for execute waves."""
        out: dict[str, Any] = {"messages": messages}
        if routing_classification is not None:
            out["routing_classification"] = routing_classification
        if workspace:
            out["workspace"] = workspace
        if continue_loop_mode:
            out["continue_loop_mode"] = True
        if synthesis_scenario:
            out["synthesis_scenario"] = synthesis_scenario
        if skill_activation is not None:
            out["skill_activation"] = skill_activation
        if mcp_state is not None:
            out.update(mcp_state)
        if tool_activation is not None:
            out["tool_activation"] = tool_activation
        return out

    @staticmethod
    def _seed_tool_activation(loop_state: LoopState) -> dict[str, Any] | None:
        """Rehydrate progressive tool activation from LoopState for graph input."""
        has_data = loop_state.sent_tool_names or loop_state.promoted_tool_names
        if not has_data:
            return None
        return {
            "sent": set(loop_state.sent_tool_names),
            "promoted": set(loop_state.promoted_tool_names),
        }

    @staticmethod
    def _snapshot_tool_activation(
        graph_output: dict[str, Any] | None,
        loop_state: LoopState,
    ) -> None:
        """Copy tool_activation from graph output back into LoopState."""
        if not graph_output:
            return
        activation = graph_output.get("tool_activation")
        if not isinstance(activation, dict):
            return
        sent = activation.get("sent")
        promoted = activation.get("promoted")
        if isinstance(sent, (set, list, tuple)):
            loop_state.sent_tool_names = set(sent)
        if isinstance(promoted, (set, list, tuple)):
            loop_state.promoted_tool_names = set(promoted)

    @staticmethod
    def _seed_skill_activation(loop_state: LoopState) -> dict[str, Any] | None:
        """Rehydrate `skill_activation` from LoopState for graph input.

        Also registers slash-invoked skills (`/skill:` expansion) via
        `mark_invoked` so the progressive loading registry tracks them.

        Returns `None` when no skill-activation data exists on the LoopState,
        so the middleware's `abefore_agent` will lazy-init a fresh dict.
        """
        has_prior = loop_state.activated_skill_names or loop_state.invoked_skill_names
        has_slash = loop_state.slash_invoked_skill_name and loop_state.slash_invoked_skill_body

        if not has_prior and not has_slash:
            return None

        activation: dict[str, Any] = {
            "sent": set(loop_state.sent_skill_names),
            "activated": set(loop_state.activated_skill_names),
            "invoked": set(loop_state.invoked_skill_names),
            "invoked_bodies": dict(loop_state.invoked_skill_bodies),
            "just_invoked": set(),
        }

        if has_slash:
            from soothe_nano.skills.registry import ProgressiveSkillRegistry

            registry = ProgressiveSkillRegistry()
            registry.mark_invoked(
                activation,
                loop_state.slash_invoked_skill_name,  # type: ignore[arg-type]
                loop_state.slash_invoked_skill_body,  # type: ignore[arg-type]
            )

        return activation

    @staticmethod
    def _snapshot_skill_activation(
        graph_output: dict[str, Any] | None,
        loop_state: LoopState,
    ) -> None:
        """Copy `skill_activation` from graph output back into LoopState.

        Also clears slash invocation signal fields — they are consumed once by
        `_seed_skill_activation` and should not persist across iterations.

        Best-effort: missing or malformed `skill_activation` is silently skipped.
        """
        if not graph_output:
            return
        activation = graph_output.get("skill_activation")
        if not isinstance(activation, dict):
            return
        loop_state.sent_skill_names = set(activation.get("sent", ()))
        loop_state.activated_skill_names = set(activation.get("activated", ()))
        loop_state.invoked_skill_names = set(activation.get("invoked", ()))
        loop_state.invoked_skill_bodies = dict(activation.get("invoked_bodies", {}))
        # Slash invocation signal consumed once — clear to prevent re-seeding
        loop_state.slash_invoked_skill_name = None
        loop_state.slash_invoked_skill_body = None

    @staticmethod
    def _seed_mcp_state(loop_state: LoopState) -> dict[str, Any] | None:
        """Rehydrate MCP progressive disclosure state from LoopState for graph input.

        Returns `None` when no MCP state exists, so middleware `abefore_agent`
        will lazy-init fresh fields.
        """
        has_data = (
            loop_state.mcp_activation_sent
            or loop_state.mcp_activation_promoted
            or loop_state.disabled_mcp_servers
            or loop_state.cached_mcp_resources
        )
        if not has_data:
            return None

        return {
            "mcp_activation": {
                "sent": set(loop_state.mcp_activation_sent),
                "promoted": set(loop_state.mcp_activation_promoted),
            },
            "disabled_mcp_servers": set(loop_state.disabled_mcp_servers),
            "cached_mcp_resources": dict(loop_state.cached_mcp_resources),
        }

    @staticmethod
    def _snapshot_mcp_state(
        graph_output: dict[str, Any] | None,
        loop_state: LoopState,
    ) -> None:
        """Copy MCP progressive disclosure state from graph output back into LoopState.

        Best-effort: missing or malformed data is silently skipped.
        """
        if not graph_output:
            return
        activation = graph_output.get("mcp_activation")
        if isinstance(activation, dict):
            sent = activation.get("sent")
            promoted = activation.get("promoted")
            if isinstance(sent, (set, list, tuple)):
                loop_state.mcp_activation_sent = set(sent)
            if isinstance(promoted, (set, list, tuple)):
                loop_state.mcp_activation_promoted = set(promoted)
        disabled = graph_output.get("disabled_mcp_servers")
        cached = graph_output.get("cached_mcp_resources")
        if isinstance(disabled, (set, list, tuple)):
            loop_state.disabled_mcp_servers = set(disabled)
        if isinstance(cached, dict):
            loop_state.cached_mcp_resources = dict(cached)

    def _snapshot_wave(
        self,
        state: LoopState,
        messages: list[BaseMessage],
        *,
        parallel_multi_step: bool,
        delegate_final_text: str | None = None,
    ) -> None:
        """Apply resolved Act-wave visible text to state.

        Resolution is centralized in :func:`~soothe.sloop.engine.execute.executor.compute_act_wave_finalize`.
        """
        root_text = (
            ""
            if parallel_multi_step
            else self._assemble_assistant_text(self._last_turn_messages(messages)).strip()
        )
        snap = compute_act_wave_finalize(
            parallel_multi_step=parallel_multi_step,
            root_assistant_text=root_text,
            delegate_final_text=delegate_final_text,
        )
        state.last_execute_wave_parallel_multi_step = parallel_multi_step
        state.last_wave_answer_from_delegate_final = provenance_is_task_delegate(snap)

    def _assemble_assistant_text(self, messages: list[BaseMessage]) -> str:
        """Extract assistant-visible text from CoreAgent stream message list.

        Matches the selection rules used for StrangeLoop final-report streaming: prefer
        concatenated `AIMessageChunk` text over a trailing non-chunk `AIMessage`.

        AIMessageChunks are token deltas of one streaming hop: they concatenate
        directly (no separator), so a word split across deltas never renders
        with a mid-word break. ToolMessages delimit CoreAgent hops, so a
        paragraph separator is inserted between hops' chunk text (loop 080c:
        hop tails rendered as "processed.Now let me").

        Args:
            messages: Messages collected from `_collect_stream` (AI entries only).

        Returns:
            Stripped assistant text, or empty string if none.
        """
        accumulated_chunks = ""
        final_ai_message_text = ""
        for msg in messages:
            if isinstance(msg, ToolMessage):
                # Hop boundary: the next AI text starts a new paragraph.
                if accumulated_chunks and not accumulated_chunks.endswith("\n\n"):
                    accumulated_chunks += "\n\n"
                continue
            if not isinstance(msg, (AIMessage, AIMessageChunk)):
                continue
            content = msg.content
            extracted_text = extract_text_from_message_content(content)

            if isinstance(msg, AIMessageChunk) and extracted_text:
                accumulated_chunks += extracted_text
            elif isinstance(msg, AIMessage) and extracted_text:
                final_ai_message_text = extracted_text

        last_ai_text = (
            accumulated_chunks
            if len(accumulated_chunks) >= len(final_ai_message_text)
            else final_ai_message_text
        )
        return last_ai_text.strip()

    @staticmethod
    def _last_turn_messages(messages: list[BaseMessage]) -> list[BaseMessage]:
        """Return AI messages/chunks belonging to the final CoreAgent hop only.

        Tool results only exist between hops, so the last ToolMessage delimits
        the final hop even when per-hop text streams as chunks only. Ledger and
        `ledger_direct` goal completion must surface the last turn, not a
        concatenation of every hop's narration.
        """
        last_tool_idx = -1
        for i, msg in enumerate(messages):
            if isinstance(msg, ToolMessage):
                last_tool_idx = i

        start = last_tool_idx + 1
        return [
            msg
            for i, msg in enumerate(messages)
            if i >= start and isinstance(msg, (AIMessage, AIMessageChunk))
        ]

    def _prior_hop_text(self, messages: list[BaseMessage]) -> str:
        """Return assembled AI text from every hop before the final one.

        Empty when the step is single-hop (no tool results delimit prior turns).
        """
        last_tool_idx = -1
        for i, msg in enumerate(messages):
            if isinstance(msg, ToolMessage):
                last_tool_idx = i
        return self._assemble_assistant_text(messages[: last_tool_idx + 1]).strip()

    def _aggregate_wave_metrics(
        self,
        step_results: list[StepExecutionRecord],
        output: str,
        messages: list[BaseMessage],
        state: LoopState,
    ) -> None:
        """Aggregate metrics from wave execution into LoopState.

        Called after an execute wave completes.

        Args:
            step_results: List of step results from the wave
            output: Combined output text from the wave
            messages: Messages from CoreAgent execution (for token extraction)
            state: LoopState to update with aggregated metrics
        """
        # Sum tool calls and subagent tasks
        total_tool_calls = sum(r.tool_call_count for r in step_results)
        total_subagent_tasks = sum(r.subagent_task_completions for r in step_results)

        # OR cap hit (any step hit cap)
        hit_cap = any(r.hit_subagent_cap for r in step_results)
        hit_tool_budget = any(r.hit_tool_budget for r in step_results)
        hit_identical_repeat = any(r.hit_identical_repeat for r in step_results)

        # Count execution failures only (recoverable per-tool errors stay in logs).
        error_count = sum(1 for r in step_results if not r.success)

        # Measure output length
        output_length = len(output) if output else 0

        # Update state
        state.last_wave_tool_call_count = total_tool_calls
        state.last_wave_subagent_task_count = total_subagent_tasks
        state.last_wave_hit_subagent_cap = hit_cap
        state.last_wave_hit_tool_budget = hit_tool_budget
        state.last_wave_hit_identical_repeat = hit_identical_repeat
        state.last_wave_output_length = output_length
        state.last_wave_error_count = error_count

        # Context window metrics with actual token usage
        from soothe.sloop.utils.token_usage import estimate_token_usage

        # IG-761: unified actual-first, estimate-on-demand API. When the
        # provider returned `usage_metadata` we use the real counts;
        # otherwise we estimate BOTH input (prompt messages) and output
        # (response content) via model-aware `count_tokens` — never output
        # alone, which undercounted total consumption.
        model_hint = None
        if self._config is not None:
            model_hint = getattr(self._config.router, "default", None)

        usage = estimate_token_usage(messages, model=model_hint)

        if usage["total_tokens"] > 0:
            state.total_tokens_used += usage["total_tokens"]
            if usage.get("source") != "actual":
                # Sticky: totals mixing estimates with real usage stay
                # approximate until the loop resets.
                state.token_usage_estimated = True
            logger.debug(
                "tokens: input=%d output=%d total=%d (actual=%s)",
                usage["input_tokens"],
                usage["output_tokens"],
                usage["total_tokens"],
                "yes" if usage.get("source") == "actual" else "estimated",
            )

    def _step_context_metrics(self, messages: list[BaseMessage]) -> tuple[int, float]:
        """Return one step's context occupancy tokens and window fraction.

        Args:
            messages: Messages collected from the step's own stream.

        Returns:
            Tuple of occupied tokens and the fraction (0..1) of the resolved
            context window.
        """
        from soothe.sloop.utils.context_window import (
            context_percentage,
            measure_context_occupancy,
            resolve_context_window_limit,
        )

        model_hint = None
        if self._config is not None:
            model_hint = getattr(self._config.router, "default", None)

        occupancy = measure_context_occupancy(messages, model=model_hint)
        return occupancy, context_percentage(occupancy, resolve_context_window_limit(self._config))

    async def execute(
        self,
        decision: AgentDecision,
        state: LoopState,
    ) -> AsyncGenerator[
        StreamEvent
        | StepExecutionRecord
        | StepWaveQueued
        | StepWaveStart
        | StepClarificationPause
        | StepCompletionReport,
        None,
    ]:
        """Execute steps based on execution mode, yielding events and results.

        This method yields stream events (custom events from tool execution)
        during execution, then yields final StepExecutionRecord objects.

        Uses router.default for tool-heavy execution phase.
        Bounds concurrent tool calls per thread via semaphore.

        Args:
            decision: AgentDecision with steps to execute
            state: Current loop state

        Yields:
            StreamEvent during execution, then StepExecutionRecord for each step.
        """
        ready_steps = decision.get_ready_steps(state.dependency_completion_ids())

        # IG-846: steps with a still-unanswered clarification ticket stay out
        # of dispatch — their ticket would immediately re-park the wave and
        # stack duplicate interrupts (loop 7e4b: `a904` queued behind `33cb`).
        # The consumed head owner is exempt (it resumes on its answered entry).
        if self._resume_routing.blocked_step_ids:
            blocked = sorted(
                s.id for s in ready_steps if s.id in self._resume_routing.blocked_step_ids
            )
            if blocked:
                logger.info(
                    "[Execute] skipping %d step(s) with pending clarification ticket(s): %s",
                    len(blocked),
                    blocked,
                )
            ready_steps = [
                s for s in ready_steps if s.id not in self._resume_routing.blocked_step_ids
            ]

        if not ready_steps:
            logger.warning("No ready steps to execute (all completed or blocked)")
            return

        # Circuit breaker (cross-graph-reentry): fail steps re-dispatched
        # too many times. Counter persists on LoopState across graph
        # re-entries. Progress-aware: before tripping, detect a deterministic
        # stall (same failure-mode signature) and attempt a guided retry
        # that steers the model off the stuck approach. A second identical
        # stall after guidance trips the breaker for real.
        tripped = self._trip_redispatch_breaker(ready_steps, state)
        for s in tripped:
            yield StepExecutionRecord(
                step_id=s.id,
                success=False,
                outcome={
                    "type": "error",
                    "error": (
                        f"Step re-dispatched {state.step_dispatch_counts[s.id] - 1} times "
                        "without progress (circuit breaker)"
                    ),
                },
                error=(
                    f"Step re-dispatched {state.step_dispatch_counts[s.id] - 1} times "
                    "without progress (circuit breaker)"
                ),
                error_type="fatal",
                duration_ms=0,
                thread_id=state.thread_id,
            )
        ready_steps = [s for s in ready_steps if s not in tripped]
        if not ready_steps:
            return

        max_parallel_tools = self._max_parallel_tools()

        has_dependency_edges = any(step.dependencies for step in decision.steps)
        effective_execution_mode = "dependency" if has_dependency_edges else decision.execution_mode
        if effective_execution_mode == "dependency" and decision.execution_mode != "dependency":
            logger.info(
                "[Execute] dependency edges present; draining plan as dependency DAG "
                "(planner mode=%s)",
                decision.execution_mode,
            )

        logger.info(
            "[Execute] steps=%d mode=%s max_parallel=%d tool_limit=%d",
            len(ready_steps),
            effective_execution_mode,
            self._max_parallel_steps,
            max_parallel_tools,
        )

        if effective_execution_mode == "parallel":
            async for item in self._run_waves(ready_steps, state):
                yield item
        elif effective_execution_mode == "dependency":
            async for item in self._execute_dependency(decision, state):
                yield item
        else:
            msg = f"Unknown execution mode: {decision.execution_mode}"
            raise ValueError(msg)

    def _max_parallel_tools(self) -> int:
        """Configured concurrent tool-call cap for a single execute step stream."""
        if self._config is None:
            return 5
        return self._config.agent.loop.concurrency.max_parallel_tools

    def _global_max_llm_calls(self) -> int:
        """Max concurrent active LLM streams across parallel steps (0=unlimited)."""
        if self._config is None:
            return 0
        return max(0, int(self._config.agent.loop.concurrency.global_max_llm_calls))

    def _build_llm_stream_semaphore(self) -> asyncio.Semaphore | None:
        """Build the LLM stream gate. None = unlimited."""
        limit = self._global_max_llm_calls()
        if limit <= 0:
            return None
        return asyncio.Semaphore(limit)

    def _step_attempts(self) -> int:
        """Total attempts allowed per step (1 + configured retries; 1 = no retry)."""
        if self._config is None:
            return 1
        try:
            retries = int(self._config.agent.loop.step_retry_max_attempts)
        except (AttributeError, TypeError, ValueError):
            return 1
        return max(1, min(11, 1 + max(0, retries)))

    def _retry_backoff(self, failed_attempt: int) -> float:
        """Exponential backoff with jitter before retry attempt `failed_attempt + 1`.

        Respects model concurrency implicitly: retries never bypass the LLM
        stream semaphore (it is re-acquired inside the next execution pass), so
        a degraded model pool is never piled onto by parallel retry storms.
        """
        base = 2.0
        max_delay = 30.0
        if self._config is not None:
            try:
                base = float(self._config.agent.loop.step_retry_backoff_base_seconds)
                max_delay = float(self._config.agent.loop.step_retry_backoff_max_seconds)
            except (AttributeError, TypeError, ValueError):
                pass
        delay = base * (2 ** max(0, failed_attempt - 1)) + random.uniform(0, max(base, 0.1))
        return max(0.0, min(delay, max_delay))

    def _wave_size(self, remaining: int) -> int:
        """Concurrent step count for the next execute batch (`0` = unlimited).

        One batch does not exhaust `execute`; callers loop until all ready steps are scheduled.
        """
        if remaining <= 0:
            return 0
        if self._max_parallel_steps <= 0:
            return remaining
        return min(self._max_parallel_steps, remaining)

    @staticmethod
    def _queued_steps(
        ready: list[StepAction],
        wave_size: int,
        queued_emitted: set[str],
    ) -> tuple[StepAction, ...]:
        """Return ready steps not in the current wave that have not been queued yet."""
        newly: list[StepAction] = []
        for step in ready[wave_size:]:
            if step.id in queued_emitted:
                continue
            queued_emitted.add(step.id)
            newly.append(step)
        return tuple(newly)

    async def _run_waves(
        self,
        ready_steps: list,
        state: LoopState,
    ) -> AsyncGenerator[
        StreamEvent
        | StepExecutionRecord
        | StepWaveQueued
        | StepWaveStart
        | StepClarificationPause
        | StepCompletionReport,
        None,
    ]:
        """Run parallel mode in waves bounded by `max_parallel_steps`."""
        idx = 0
        n = len(ready_steps)
        queued_emitted: set[str] = set()
        while idx < n:
            w = self._wave_size(n - idx)
            chunk = ready_steps[idx : idx + w]
            if sum(1 for s in chunk if getattr(s, "kind", None) == "eval") > 1:
                # Step-scoped sinks keep verdicts isolated even here, but
                # multiple evals in one wave is a scheduler anomaly worth
                # surfacing (ROOT_EVAL expects one eval per boundary).
                logger.debug(
                    "[Execute] wave chunk contains %d eval steps (%s); expected at most one",
                    len(chunk),
                    ", ".join(s.id for s in chunk),
                )
            if idx == 0:
                queued = self._queued_steps(ready_steps, w, queued_emitted)
                if queued:
                    yield StepWaveQueued(steps=queued)
            idx += w
            yield StepWaveStart(steps=tuple(chunk))
            paused = False
            async for item in self._run_wave(chunk, state):
                yield item
                if isinstance(item, StepClarificationPause):
                    paused = True
            if paused:
                logger.info(
                    "[Execute] clarification pause in wave; not scheduling "
                    "further waves so the station can route to await_clarification"
                )
                break

    def _append_step_ledger_pair(
        self,
        state: LoopState,
        step: StepAction,
        raw: Any,
        step_report: str | None = None,
    ) -> None:
        """Append the Human/AI ledger pair for one finished parallel step.

        Args:
            state: Loop state whose `loop_messages` list is extended.
            step: The step this pair belongs to.
            raw: Gather slot payload — `None`, a :class:`BaseException`, or
                :class:`_ExecuteStepResult`.
            step_report: Detailed step completion report for this step, if any.
        """
        from langchain_core.messages import AIMessage

        if isinstance(raw, _ExecuteStepResult) and raw.paused_by_clarification:
            # A clarification-paused step has not finished; the resumed
            # dispatch writes the single authoritative pair.
            return

        # Prefer the dispatch-time envelope from the result (byte-identical
        # to the human input the CoreAgent actually saw). Recomposition is a
        # fallback for gather-failure slots, where `raw` is an exception and
        # no dispatch-time envelope exists.
        envelope = (
            raw.envelope
            if isinstance(raw, _ExecuteStepResult) and raw.envelope
            else self._compose_execute_step_envelope(step, loop_state=state)
        )
        from soothe.sloop.utils.ledger_compaction import (
            compact_execute_human_content,
        )

        human_msg = LoopHumanMessage(
            content=compact_execute_human_content(step, envelope=envelope),
            thread_id=state.thread_id,
            iteration=state.iteration,
            goal_summary=(state.goal[:200] if state.goal else None),
            workspace=state.workspace,
            phase="execute_step",
            step_id=step.id,
            step_kind=step.kind,
            core_agent_message_id=(
                None if gather_failed(raw) else getattr(raw, "human_core_agent_message_id", None)
            ),
        )
        if gather_failed(raw):
            ai_err_msg = LoopAIMessage(
                content=self._clean_ledger_text(""),
                thread_id=state.thread_id,
                iteration=state.iteration,
                phase="execute_step",
                step_id=step.id,
                step_kind=step.kind,
            )
            _record_ledger_message(self._context_engine, human_msg, "execute_step")
            _record_ledger_message(self._context_engine, ai_err_msg, "execute_step")
            return

        # unpack _ExecuteStepResult dataclass
        result: _ExecuteStepResult = raw
        content = self._clean_ledger_text(result.final_assistant_text)

        # Debug logging for step execution ledger
        logger.debug(
            "[Ledger] step=%s success=%s input='%s' output='%s' ai_text_len=%d",
            step.id,
            result.step_result.success if result.step_result else False,
            preview_first(step.description, 80),
            preview_first(result.output or "", 80),
            len(content),
        )

        ai_messages = [m for m in result.messages if isinstance(m, AIMessage)]
        final_ai = ai_messages[-1] if ai_messages else None
        meta = getattr(final_ai, "response_metadata", {}) if final_ai is not None else {}
        ai_msg = LoopAIMessage(
            content=content,
            thread_id=state.thread_id,
            iteration=state.iteration,
            phase="execute_step",
            step_id=step.id,
            step_kind=step.kind,
            response_metadata=meta,
            core_agent_message_id=result.ai_core_agent_message_id,
            step_report=step_report,
        )
        _record_ledger_message(self._context_engine, human_msg, "execute_step")
        _record_ledger_message(self._context_engine, ai_msg, "execute_step")

    def _backfill_step_report_ledger_row(self, step_id: str, step_report: str) -> None:
        """Attach a late step report to its already-recorded ledger row.

        Best-effort by design: the ledger pair is already durable evidence,
        so a failed backfill only drops the report detail. The guard
        tolerates test doubles that carry no ledger manager.
        """
        engine = self._context_engine
        if engine is None:
            return
        try:
            engine.ledger.set_step_report(step_id, step_report)
        except GraphInterrupt:
            # A pause must never be swallowed by the report backfill.
            raise
        except Exception:
            logger.warning(
                "Step report backfill failed for step %s; ledger row keeps step_report=None",
                step_id,
                exc_info=True,
            )

    def _final_hop_text(self, step_messages: list[BaseMessage]) -> str:
        """Return final assistant text from the last CoreAgent hop only."""
        turn_messages = self._last_turn_messages(step_messages)
        ai_messages = [m for m in turn_messages if isinstance(m, AIMessage)]
        ai_chunks = [m for m in turn_messages if isinstance(m, AIMessageChunk)]
        final_ai = ai_messages[-1] if ai_messages else None
        content = ""
        if ai_chunks:
            content = self._assemble_assistant_text(turn_messages).strip()
        if not content and final_ai is not None:
            content = extract_text_from_message_content(getattr(final_ai, "content", None)).strip()
        return content

    def _resolve_final_assistant_text(
        self,
        *,
        messages: list[BaseMessage],
        output: str,
        hit_tool_budget: bool,
        tool_payload_lines: frozenset[str],
    ) -> str:
        """Decide the canonical final assistant text for one execute step.

        Single decision point, computed after the continuation/retry merges:
        last-hop assistant text, else the pre-budget hop text when the tool
        budget cut the stream, else the accumulated buffer with tool payload
        lines stripped.

        Args:
            messages: Merged messages collected from the step's streams.
            output: Merged accumulated text buffer (ledger fallback).
            hit_tool_budget: True when the per-step tool budget stopped the
                stream mid-hop.
            tool_payload_lines: Collector-recorded tool payload lines
                (post-truncation) for exact-match stripping.

        Returns:
            The step's final assistant text, possibly empty.
        """
        ai_text = self._final_hop_text(messages)
        if ai_text:
            return ai_text
        if hit_tool_budget:
            pre_tool_ai_text = self._pre_budget_text(messages)
            if pre_tool_ai_text:
                return pre_tool_ai_text
        return self._strip_tool_payloads(output or "", tool_payload_lines=tool_payload_lines)

    def _pre_budget_text(self, messages: list[BaseMessage]) -> str:
        """Return assistant text from the hop preceding the final ToolMessage.

        When the tool budget cuts the stream, the post-tool synthesis hop never
        happens — the hop right before the budget-tripping ToolMessage carries
        the last assistant narration. Truncating at that ToolMessage and
        re-running the last-turn extraction keeps the same hop-delimiting rules
        as the non-cut path instead of concatenating every hop's narration.
        """
        last_tool_idx = -1
        for i, msg in enumerate(messages):
            if isinstance(msg, ToolMessage):
                last_tool_idx = i
        if last_tool_idx <= 0:
            return ""
        return self._final_hop_text(messages[:last_tool_idx])

    def _strip_tool_payloads(
        self,
        output: str,
        *,
        tool_payload_lines: frozenset[str],
    ) -> str:
        """Drop tool payload lines from the fallback output buffer.

        Tool payload lines are exactly the lines the stream collector
        appended from tool results (post-truncation) — exact-match stripping
        removes them without any content-shape heuristics, and blank-line
        paragraph structure is preserved.

        Args:
            output: Accumulated stream buffer (may be empty).
            tool_payload_lines: Collector-recorded payload lines for this step.

        Returns:
            Assistant narration lines in original order, or "" when the
            buffer holds only tool payloads.
        """
        if not output:
            return ""
        payload_lines = tool_payload_lines
        if not payload_lines:
            return output.strip()
        kept: list[str] = []
        pending_blank = False
        for line in output.splitlines():
            if not line.strip():
                pending_blank = True
                continue
            if line.strip() in payload_lines:
                continue
            if kept and pending_blank:
                kept.append("")
            pending_blank = False
            kept.append(line)
        return "\n".join(kept).strip()

    @staticmethod
    def _clean_ledger_text(content: str) -> str:
        """Finalize execute-step ledger AI content without synthetic fallbacks."""
        return (content or "").strip()

    def _report_pair_content(
        self,
        step: StepAction,
        result: _ExecuteStepResult,
        state: LoopState,
    ) -> tuple[str, str]:
        """Return compact execute-step human/ai pair for completion reporting."""
        # Prefer the dispatch-time envelope (see `_append_step_ledger_pair`);
        # recomposition is a fallback for direct-construction fixtures.
        envelope = (
            result.envelope
            if result.envelope
            else self._compose_execute_step_envelope(step, loop_state=state)
        )
        from soothe.sloop.utils.ledger_compaction import (
            compact_execute_human_content,
        )

        human = compact_execute_human_content(step, envelope=envelope)
        ai = self._clean_ledger_text(result.final_assistant_text)
        return human, ai

    @staticmethod
    def _report_outcome_brief(result: _ExecuteStepResult) -> str:
        """Return bounded outcome metadata and tool heads for report generation."""
        outcome = getattr(result.step_result, "outcome", None) or {}
        parts: list[str] = []
        if isinstance(outcome, dict):
            for key in ("step_input", "output_summary", "prior_ai_output", "execution_metrics"):
                value = outcome.get(key)
                if value:
                    parts.append(f"{key}: {str(value)[:_REPORT_OUTCOME_PART_CAP]}")
        heads: list[str] = []
        for call in _aggregate_tool_calls_from_step_messages(result.messages):
            if len(heads) >= 8:
                break
            name = (call.get("name") or "tool").strip()[:64]
            head = _first_arg_head_for_tool_call(call)[:120]
            heads.append(f"{name}({head})" if head else name)
        if heads:
            parts.append("tool calls: " + ", ".join(heads))
        return "\n".join(parts)

    async def _step_report_card(
        self,
        step: StepAction,
        result: _ExecuteStepResult,
        state: LoopState,
    ) -> tuple[StepCompletionReport | None, str | None]:
        """Return the display card payload and the detailed ledger report.

        Returns ``(None, None)`` when no summary line applies (eval steps,
        toolless direct replies, empty pairs). The report is absent for
        excluded and failed steps; it never enters the display payload.
        """
        output = await self._summarize_step_report(step, result, state)
        if output is None:
            return None, None
        _, ai = self._report_pair_content(step, result, state)
        hit_tool_budget = bool(result.step_result and result.step_result.hit_tool_budget)
        return (
            StepCompletionReport(
                step_id=step.id,
                summary=output.summary,
                iteration=state.iteration,
                last_agent_message=ai,
                reason=TOOL_BUDGET_EXHAUSTED if hit_tool_budget else None,
            ),
            output.report or None,
        )

    async def _summarize_step_report(
        self,
        step: StepAction,
        result: _ExecuteStepResult,
        state: LoopState,
    ) -> StepCompletionOutput | None:
        """Produce the structured display line and report, or None when excluded."""
        from soothe.sloop.engine.execute.step_completion_report import (
            StepCompletionOutput,
            summarize_step_report,
        )

        if self._fast_model is None or self._config is None:
            return None
        # Eval steps close with a structured coverage_verdict that is already
        # the cognition line; a summarization call would restate it at
        # fast-model latency on the critical path between steps.
        if step.kind == "eval":
            return None
        # A toolless direct reply needs no card line: the streamed answer is
        # already user-visible and there is no work to summarize.
        rec = result.step_result
        if (
            rec is not None
            and rec.success
            and not rec.tool_call_count
            and not rec.subgraph_tool_call_count
        ):
            return None
        # A failed step keeps its deterministic line and carries no report.
        if rec is not None and not rec.success:
            error_msg = rec.error or "unknown error"
            line = f"Step failed: {error_msg[:200]}"
            if rec.retry_attempt > 1:
                line += (
                    f" (after {rec.retry_attempt} attempts; "
                    f"prior attempts made "
                    f"{rec.prior_attempts_tool_calls} tool calls over "
                    f"{rec.prior_attempts_duration_ms / 1000:.1f}s)"
                )
            return StepCompletionOutput(summary=line, report="")
        human, ai = self._report_pair_content(step, result, state)
        if not human.strip() and not ai.strip():
            return None
        return await summarize_step_report(
            human_content=human,
            ai_content=ai,
            outcome_content=self._report_outcome_brief(result),
            fast_model=self._fast_model,
            soothe_config=self._config,
            goal_trace=self._goal_trace,
        )

    @classmethod
    def _derive_progress_hint(
        cls,
        *,
        steps_completed: int,
        steps_failed: int,
        tool_calls: list[ToolCallHead],
        evidence_excerpts: list[str],
    ) -> Literal["none", "low", "medium", "high"]:
        """Deterministic progress hint over wave outputs.

        Structural signals only (rule 9): failure count, tool-call presence
        and evidence presence. No text-content heuristics.
        """
        if steps_failed > 0:
            return "low"
        if not tool_calls and not evidence_excerpts:
            return "none"
        if tool_calls and evidence_excerpts:
            return "high"
        return "medium"

    def _update_prior_progress(
        self,
        state: LoopState,
        steps: list[StepAction],
        gather_results: list[Any],
    ) -> None:
        """Refresh `state.prior_progress` from the wave just appended to the ledger.

        Pure-function over wave outputs; no I/O. Always overwrites
        `state.prior_progress` so the digest reflects the most recent wave.
        """
        steps_completed = 0
        steps_failed = 0
        tool_calls: list[ToolCallHead] = []
        evidence_excerpts: list[str] = []
        step_summaries: list[WaveStepProgress] = []
        excerpt_prefixes: set[str] = set()

        for i, step in enumerate(steps):
            step_id = (step.id or "").strip()[:64]
            description = (step.full_description or step.description or step_id or "step").strip()[
                :500
            ]
            status: Literal["completed", "failed", "unknown"] = "unknown"
            outcome_preview = ""
            raw = gather_slot(gather_results, i)
            if gather_failed(raw):
                steps_failed += 1
                status = "failed"
                outcome_preview = (
                    str(raw)[:200] if isinstance(raw, BaseException) else "step failed"
                )
            else:
                result: _ExecuteStepResult = raw
                if result.step_result and result.step_result.success:
                    steps_completed += 1
                    status = "completed"
                else:
                    steps_failed += 1
                    status = "failed"
                    if result.step_result:
                        outcome_preview = (result.step_result.error or "").strip()[:200]

                # Tool call heads: aggregate per-call across streamed chunks
                # (per-chunk `tool_calls` is partial; real name/args live across
                # `tool_call_chunks` deltas).
                for call in _aggregate_tool_calls_from_step_messages(result.messages):
                    if len(tool_calls) >= 8:
                        break
                    name = (call.get("name") or "tool").strip()[:64]
                    head = _first_arg_head_for_tool_call(call)
                    tool_calls.append(ToolCallHead(name=name, head=head[:120]))

                # Evidence excerpt: assistant prose, then tool evidence fallback.
                ai_messages = [m for m in result.messages if isinstance(m, AIMessage)]
                final_ai = ai_messages[-1] if ai_messages else None
                excerpt_src = ""
                if final_ai is not None:
                    excerpt_src = extract_text_from_message_content(
                        getattr(final_ai, "content", None)
                    ).strip()
                    if not excerpt_src:
                        excerpt_src = self._assemble_assistant_text(
                            self._last_turn_messages(result.messages)
                        ).strip()
                if not excerpt_src:
                    excerpt_src = _last_tool_result_block(result.messages)
                if not excerpt_src and result.step_result:
                    excerpt_src = _outcome_summary_text(result.step_result.outcome)
                if not excerpt_src and result.delegate_final:
                    excerpt_src = (result.delegate_final or "").strip()
                if excerpt_src and not is_error_tool_result_text(excerpt_src):
                    excerpt = excerpt_src[:200]
                    if status == "completed" or not outcome_preview:
                        outcome_preview = excerpt
                    prefix = excerpt[:64]
                    if prefix not in excerpt_prefixes:
                        excerpt_prefixes.add(prefix)
                        evidence_excerpts.append(excerpt)

            if len(step_summaries) < 8:
                step_summaries.append(
                    WaveStepProgress(
                        step_id=step_id,
                        description=description,
                        status=status,
                        outcome_preview=outcome_preview,
                    )
                )

        # Keep last 3 excerpts (most recent steps).
        if len(evidence_excerpts) > 3:
            evidence_excerpts = evidence_excerpts[-3:]

        hint = self._derive_progress_hint(
            steps_completed=steps_completed,
            steps_failed=steps_failed,
            tool_calls=tool_calls,
            evidence_excerpts=evidence_excerpts,
        )

        prev = state.prior_progress
        wave_index = 0
        if prev is not None and prev.iteration == state.iteration:
            wave_index = prev.wave_index + 1

        state.prior_progress = PriorProgressDigest(
            iteration=state.iteration,
            wave_index=wave_index,
            steps_completed=steps_completed,
            steps_failed=steps_failed,
            tool_calls=tool_calls,
            evidence_excerpts=evidence_excerpts,
            step_summaries=step_summaries,
            derived_progress_hint=hint,
        )

    async def _run_wave(
        self,
        steps: list,
        state: LoopState,
    ) -> AsyncGenerator[
        StreamEvent | StepExecutionRecord | StepClarificationPause | StepCompletionReport, None
    ]:
        """Execute steps in parallel with isolated threads.

        Stream events are merged onto a shared queue and yielded as they arrive so
        daemon/TUI clients see tool and subagent activity during the wave, not only
        after `asyncio.gather` completes.

        Args:
            steps: Steps to execute
            state: Loop state

        Yields:
            StreamEvent chunks in arrival order, then each `StepExecutionRecord` when its step
            finishes (completion order, not necessarily step list order).
        """
        # Branched LangGraph thread_id for parallel checkpoint isolation; StepExecutionRecord keeps logical thread_id.
        logical_tid = state.thread_id
        continue_loop_mode = bool(getattr(state, "continue_loop", False))
        n_steps = len(steps)
        live_queue: asyncio.Queue[_ParallelLiveQueueItem] = asyncio.Queue()
        gather_results: list[Any] = [None] * n_steps
        step_wave_index: dict[str, int] = {step.id: i for i, step in enumerate(steps)}
        completion_report_tasks: dict[
            str, asyncio.Task[tuple[StepCompletionReport | None, str | None]]
        ] = {}

        async def _run_parallel_step(step: StepAction) -> None:
            sid = step.id
            max_attempts = self._step_attempts()
            attempt = 1
            prior_tool_calls = 0
            prior_duration_ms = 0
            while True:
                error_preview = "Step execution failed"
                attempt_context_pct = 0.0
                try:
                    # Per-step thread isolation; predecessor context flows via
                    # message injection (no checkpoint fork — see RFC-223 revised).
                    # Retries re-enter the step's prior fork thread so the
                    # checkpointer preserves the failed attempt's tool calls
                    # and session history (same-thread recovery).
                    payload = await self._run_step(
                        step,
                        logical_tid,
                        state.workspace,
                        routing_classification=getattr(state, "routing_classification", None),
                        continue_loop_mode=continue_loop_mode,
                        loop_state=state,
                        live_event_queue=live_queue,
                        reuse_prior_thread=attempt > 1,
                    )
                except asyncio.CancelledError as exc:
                    # Enqueue the terminal outcome so the wave consumer's
                    # blocking `live_queue.get()` wakes and can cancel sibling
                    # steps before the cancellation propagates; a bare
                    # re-raise leaves the consumer waiting forever.
                    live_queue.put_nowait(_ParallelStepDone(sid, exc))
                    raise
                except GraphInterrupt as exc:
                    # A pause escaping the step stream must reach the graph
                    # runtime, not become a failed step. Same enqueue-first
                    # rule: the consumer must observe the terminal outcome.
                    live_queue.put_nowait(_ParallelStepDone(sid, exc))
                    raise
                except Exception as exc:
                    # Raw escape (raised outside the step collector's try:
                    # config/budget construction, or a collector bug). The
                    # collector already implements dispatch retries for
                    # in-stream exceptions, so raw escapes report
                    # immediately instead of burning retries. The sentinel
                    # MUST be enqueued — the wave consumer blocks until
                    # n_steps completions arrive; a task dying bare would
                    # hang the drain.
                    logger.error(
                        "Step %s escaped with a raw exception (no retry): %s",
                        sid,
                        exc,
                        exc_info=exc,
                    )
                    live_queue.put_nowait(_ParallelStepDone(sid, exc))
                    return
                else:
                    if not isinstance(payload, _ExecuteStepResult):
                        live_queue.put_nowait(_ParallelStepDone(sid, payload))
                        return
                    record = payload.step_result
                    if (
                        record is None
                        or record.success
                        or payload.paused_by_clarification
                        or record.error_type in ("fatal", "timeout")
                    ):
                        # Final outcome: success, paused (resumes after the
                        # user answers), breaker-fatal, or dispatch-timeout —
                        # timeouts already consumed their dedicated
                        # dispatch_retry_max retries inside the step stream, so
                        # this layer must not double-retry them.
                        if record is not None and attempt > 1:
                            _stamp_retry_meta(
                                record,
                                attempt=attempt,
                                prior_tool_calls=prior_tool_calls,
                                prior_duration_ms=prior_duration_ms,
                                recovered=record.success,
                            )
                        if record is not None and not payload.paused_by_clarification:
                            completion_report_tasks[sid] = asyncio.create_task(
                                self._step_report_card(step, payload, state)
                            )
                        live_queue.put_nowait(_ParallelStepDone(sid, payload))
                        return
                    # Failed record → retryable.
                    if attempt >= max_attempts:
                        # Attempts exhausted and still failed: the retry did
                        # NOT recover — `recovered_by_retry` stays False.
                        _stamp_retry_meta(
                            record,
                            attempt=attempt,
                            prior_tool_calls=prior_tool_calls,
                            prior_duration_ms=prior_duration_ms,
                            recovered=False,
                        )
                        live_queue.put_nowait(_ParallelStepDone(sid, payload))
                        return
                    error_preview = (record.error or "Step failed").strip()[:200]
                    prior_tool_calls += record.tool_call_count
                    prior_duration_ms += record.duration_ms
                    attempt_context_pct = record.context_percentage_consumed
                # Retry path: emit a live notice, then back off before the
                # next attempt (the LLM stream semaphore is re-acquired by the
                # next execution pass, so retries never bypass model
                # concurrency).
                delay_ms = int(self._retry_backoff(attempt) * 1000)
                live_queue.put_nowait(
                    StepRetryNotice(
                        step_id=sid,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        error_preview=error_preview,
                        prior_tool_calls=prior_tool_calls,
                        prior_duration_ms=prior_duration_ms,
                        next_backoff_ms=delay_ms,
                        context_percentage_consumed=attempt_context_pct,
                    )
                )
                logger.warning(
                    "Step %s failed (attempt %d/%d): %s — retrying in %dms",
                    sid,
                    attempt,
                    max_attempts,
                    error_preview,
                    delay_ms,
                )
                await asyncio.sleep(delay_ms / 1000)
                attempt += 1

        tasks = [asyncio.create_task(_run_parallel_step(step)) for step in steps]

        all_step_results: list[StepExecutionRecord] = []
        single_wave_messages: list[BaseMessage] = []
        wave_delegate_final = ""
        wave_delegate_parts: list[str] = []
        completed = 0
        unknown_done = 0

        def _finalize_gathered_wave() -> None:
            """Record the finalize snapshot and wave metrics for gathered steps.

            Runs at normal wave end and before a cancel/interrupt unwinds the
            drain loop, so already-finished steps keep their evidence.
            """
            merged_parallel_delegate = "\n\n---\n\n".join(wave_delegate_parts)
            if n_steps > 1:
                self._snapshot_wave(
                    state,
                    [],
                    parallel_multi_step=True,
                    delegate_final_text=merged_parallel_delegate or None,
                )
            else:
                self._snapshot_wave(
                    state,
                    single_wave_messages,
                    parallel_multi_step=False,
                    delegate_final_text=wave_delegate_final or None,
                )
            if all_step_results:
                # For parallel, use max output length across steps
                output_lengths = [
                    r.outcome.get("size_bytes", 0)
                    for r in all_step_results
                    if r.success and r.outcome
                ]
                max_output_len = max(output_lengths) if output_lengths else 0
                # Token totals: per-step messages were aggregated above when each step finished.
                self._aggregate_wave_metrics(all_step_results, "", [], state)
                state.last_wave_output_length = max_output_len

        drain_completed = False
        try:
            while completed + unknown_done < n_steps:
                item = await live_queue.get()
                if isinstance(item, _ParallelStepDone):
                    sid = item.step_id
                    wave_i = step_wave_index.get(sid)
                    if wave_i is None:
                        unknown_done += 1
                        logger.error(
                            "Parallel wave drain received completion for unknown "
                            "step_id=%r (%d unknown so far); skipping",
                            sid,
                            unknown_done,
                        )
                        if completed + unknown_done >= n_steps:
                            # Defensive exit: unknown sentinels consumed the
                            # expected completion slots, so outstanding step
                            # tasks may never enqueue. Cancel them here — the
                            # finally gather below reaps them — instead of
                            # waiting for sentinels that never arrive.
                            for task in tasks:
                                if not task.done():
                                    task.cancel()
                        continue
                    completed += 1
                    result = item.payload
                    if isinstance(result, (asyncio.CancelledError, GraphInterrupt)):
                        # A cancelled / interrupted step is terminal for the
                        # whole wave — it is NOT a failed-step record. Record
                        # the finalize snapshot and wave metrics for the
                        # already-gathered siblings (their ledger pairs were
                        # written per-step), cancel the sibling steps, then
                        # propagate so the graph runtime sees the pause or
                        # cancellation. Without this branch the wait loop
                        # below would block forever: the step task re-raised
                        # without yielding a normal completion item.
                        _finalize_gathered_wave()
                        for task in tasks:
                            if not task.done():
                                task.cancel()
                        raise result
                    gather_results[wave_i] = result
                    if isinstance(result, Exception):
                        logger.error(
                            "Parallel step %s failed with exception: %s",
                            sid,
                            result,
                            exc_info=result,
                        )
                        # Capture the full traceback so the exact crash site
                        # survives in the step.completed event payload (the
                        # `error` field), not just `str(exc)`.
                        parallel_error = extract_error_message(
                            result, "Parallel step execution failed"
                        )
                        if not _is_transient_error(result):
                            tb = "".join(
                                traceback.format_exception(
                                    type(result), result, result.__traceback__
                                )
                            ).strip()
                            if tb:
                                parallel_error = (
                                    f"{parallel_error}\n\n{tb}" if parallel_error else tb
                                )
                        step_result = StepExecutionRecord(
                            step_id=sid,
                            success=False,
                            outcome={"type": "error", "error": parallel_error},
                            error=parallel_error,
                            # Wave-gather placeholder severity: a raw escape
                            # carries no executor classification, and
                            # recoverable tool-network failures never reach
                            # this slot (the collector converts them to
                            # failed records).
                            error_type="fatal",
                            duration_ms=0,
                            thread_id=state.thread_id,
                            subagent_task_completions=0,
                            hit_subagent_cap=False,
                            hit_tool_budget=False,
                            hit_identical_repeat=False,
                        )
                        all_step_results.append(step_result)
                        self._append_step_ledger_pair(state, steps[wave_i], result)
                        yield step_result
                    else:
                        # result is _ExecuteStepResult dataclass
                        res: _ExecuteStepResult = result
                        if n_steps == 1:
                            single_wave_messages = res.messages
                            wave_delegate_final = res.delegate_final
                        df = (res.delegate_final or "").strip()
                        if df:
                            wave_delegate_parts.append(df)
                        if res.step_result:
                            if res.messages:
                                self._aggregate_wave_metrics(
                                    [res.step_result],
                                    res.output or "",
                                    res.messages,
                                    state,
                                )
                            # The fast-model completion report is awaited
                            # after the drain loop (IG-831 P11): awaiting
                            # inline here stalls live events from
                            # still-running siblings for up to the report
                            # deadline per finished step.
                            all_step_results.append(res.step_result)
                            # Write the ledger pair before yielding: a
                            # consumer that stops consuming throws
                            # GeneratorExit at the yield point, and code
                            # after it would never run. Paused steps write no
                            # pair — the resumed dispatch owns the single
                            # authoritative pair.
                            self._append_step_ledger_pair(state, steps[wave_i], res)
                            # A clarification (tool_approval / ask_user) paused
                            # the step mid-stream — it resumes after the user
                            # answers. Do NOT yield the StepExecutionRecord to
                            # node_execute: that would fire step_completed,
                            # causing the TUI to mark the card as done and
                            # remove it. On resume, a new step_started for the
                            # same step_id would then create a duplicate card.
                            # Instead, keep the card in its running state so
                            # the resume path re-attaches to the existing card.
                            # The pause event is what stops the drain loops: a
                            # paused step is not consumed by the DAG, so
                            # re-dispatching it would replay the unanswered
                            # interrupt forever.
                            if res.paused_by_clarification:
                                yield StepClarificationPause(
                                    step_id=sid,
                                    paused_result=res.step_result,
                                )
                            else:
                                yield res.step_result
                else:
                    yield item
            drain_completed = True
        except asyncio.CancelledError:
            for task in completion_report_tasks.values():
                if not task.done():
                    task.cancel()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            # On a normal drain completion the report tasks survive for the
            # post-drain gather below; on unwind (cancel, interrupt,
            # GeneratorExit) they are cancelled so nothing hangs.
            if not drain_completed:
                for task in completion_report_tasks.values():
                    if not task.done():
                        task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        # Post-drain report gather (IG-831 P11): the live-event drain is
        # fully consumed, so fast-model report awaits can no longer stall
        # sibling activity. Ledger rows were already written per step; the
        # detailed report is backfilled onto its row. A failing report is
        # logged and skipped — it must never block wave teardown.
        try:
            for sid, report_task in completion_report_tasks.items():
                try:
                    pair = await report_task
                except asyncio.CancelledError:
                    raise
                except GraphInterrupt:
                    # A pause must never be swallowed by report gathering.
                    raise
                except Exception:
                    logger.warning(
                        "Step completion report for %s failed; skipping",
                        sid,
                        exc_info=True,
                    )
                    continue
                if pair is None:
                    continue
                report, step_report = pair
                if step_report:
                    self._backfill_step_report_ledger_row(sid, step_report)
                if report is not None:
                    yield report
        finally:
            # GeneratorExit at a `yield report` above (consumer stopped
            # consuming) must not strand pending report tasks.
            for task in completion_report_tasks.values():
                if not task.done():
                    task.cancel()

        # RFC-214: parallel waves must update the ledger so Plan-assess
        # receives prior execute evidence via `state.loop_messages`.
        self._update_prior_progress(state, steps, gather_results)

        _finalize_gathered_wave()

    async def _execute_dependency(
        self,
        decision: AgentDecision,
        state: LoopState,
    ) -> AsyncGenerator[
        StreamEvent
        | StepExecutionRecord
        | StepWaveQueued
        | StepWaveStart
        | StepClarificationPause
        | StepCompletionReport,
        None,
    ]:
        """Execute steps respecting dependency DAG.

        Args:
            decision: AgentDecision with dependency information
            state: Loop state

        Yields:
            StreamEvent during execution, then StepExecutionRecord.
        """
        local_done = set(state.dependency_completion_ids())
        failed_sticky: set[str] = set()
        queued_emitted: set[str] = set()

        while True:
            ready_all = decision.get_ready_steps(local_done)
            # IG-846: never re-dispatch a step whose clarification ticket is
            # still unanswered (it waits for its own ticket to reach head).
            blocked_step_ids = self._resume_routing.blocked_step_ids
            ready = [
                s for s in ready_all if s.id not in failed_sticky and s.id not in blocked_step_ids
            ]
            if not ready:
                break
            tripped = self._trip_redispatch_breaker(ready, state)
            failed_sticky.update(s.id for s in tripped)
            for s in tripped:
                result = StepExecutionRecord(
                    step_id=s.id,
                    success=False,
                    outcome={
                        "type": "error",
                        "error": (
                            f"Step re-dispatched {state.step_dispatch_counts[s.id] - 1} times "
                            "without progress (circuit breaker)"
                        ),
                    },
                    error=(
                        f"Step re-dispatched {state.step_dispatch_counts[s.id] - 1} times "
                        "without progress (circuit breaker)"
                    ),
                    error_type="fatal",
                    duration_ms=0,
                    thread_id=state.thread_id,
                )
                yield result
            # Re-derive from `ready_all` for the dispatch chunk, keeping BOTH
            # exclusion sets — the blocked filter must survive the breaker
            # pass (it previously re-admitted blocked steps here).
            ready = [
                s for s in ready_all if s.id not in failed_sticky and s.id not in blocked_step_ids
            ]
            if not ready:
                break
            w = self._wave_size(len(ready))
            chunk = ready[:w]
            await self._hydrate_dependents(chunk, state, decision)
            queued = self._queued_steps(ready, w, queued_emitted)
            if queued:
                yield StepWaveQueued(steps=queued)
            yield StepWaveStart(steps=tuple(chunk))
            paused_step_ids: set[str] = set()
            async for item in self._run_wave(chunk, state):
                yield item
                if isinstance(item, StepExecutionRecord):
                    if item.success:
                        local_done.add(item.step_id)
                    else:
                        failed_sticky.add(item.step_id)
                elif isinstance(item, StepClarificationPause):
                    paused_step_ids.add(item.step_id)
            if paused_step_ids:
                logger.info(
                    "[Execute] step(s) %s paused on clarification; ending wave "
                    "drain so the station can route to await_clarification",
                    sorted(paused_step_ids),
                )
                break

        _log_residual_steps(decision, local_done=local_done, failed_sticky=failed_sticky)

    async def _run_step(
        self,
        step: StepAction,
        thread_id: str,
        workspace: str | None = None,
        *,
        routing_classification: Any | None = None,
        continue_loop_mode: bool = False,
        loop_state: LoopState | None = None,
        live_event_queue: asyncio.Queue[_ParallelLiveQueueItem] | None = None,
        reuse_prior_thread: bool = False,
    ) -> _ExecuteStepResult:
        """Execute single step, collecting events for the parallel merge queue.

        With `live_event_queue` (parallel execute), stream chunks are pushed
        upstream immediately and not duplicated on `result.events`.
        """
        start = time.perf_counter()
        # IG-846: per-step capture flags — the shared wave inbox head never
        # classifies this step (loop 7e4b: sibling tickets parked completed
        # steps as zombies).
        capture_state = _StepCaptureState()
        # IG-846: the resume payload belongs to the consumed ticket's owner
        # step; siblings never inherit the payload, the ask_user marker, the
        # interrupted-thread reuse, or another step's prior duration.
        routing = self._resume_routing
        resume_payload_for_step = (
            routing.payload
            if routing.payload is not None and step.id == routing.owner_step_id
            else None
        )

        def _step_paused() -> bool:
            """This step paused on a clarification: its own capture flag or
            its own queued ticket — never a sibling's (single source for the
            deliverable gate, duration, and pause classification)."""

            return capture_state.captured_for_step or self._step_has_pending_ticket(step.id)

        # IG-846: prior segments come from this step's own pause snapshots
        # (segment-local active time, persisted by the station at each pause).
        # The shared `loop_state.resume_ticket` is owner metadata only and
        # never enters this step's duration.
        prior_segments_ms = sum(
            int(getattr(e, "duration_ms", 0) or 0)
            for e in self._pause_executions_by_step.get(step.id, ())
        )
        events: list[StreamEvent] = []
        output = ""
        # Dispatch-time step envelope; composed before the stream and read
        # back from `_ExecuteStepResult.envelope` by the ledger/report pair
        # builders so it is composed exactly once per dispatch.
        envelope = ""
        # Declared before try-block so partial progress survives into the
        # except handler for failure-mode recording.
        messages: list[BaseMessage] = []
        # Collector-recorded tool payload lines (post-truncation), unioned
        # across continuation hops and action retries; consumed by the
        # fallback-output stripper at final-assistant-text resolution.
        tool_payload_lines: set[str] = set()
        main_tool_call_count = 0
        budget = _ActStreamBudget(
            max_subagent_tasks_per_wave=self._max_subagent_tasks_per_wave(),
            max_tool_calls_per_step=self._max_tool_calls_per_step(step, loop_state),
        )
        init_tool_call_args_registry()

        # Step-scoped decompose sinks: bound into the decompose runtime so
        # tools queue into these lists, then drained into the executor-level
        # merge targets after the stream. Parallel steps never share them.
        step_proposals: list[Any] = []
        step_verdicts: list[dict[str, Any]] = []
        step_clarifications: list[dict[str, Any]] = []

        decompose_tokens = None
        try:
            logger.debug(
                "execute step: id=%s desc=%s tool_budget=%d",
                step.id,
                preview_first(step.description, 100),
                budget.max_tool_calls_per_step,
            )
            self._emit_pce("step_started", step=step)

            # Thread isolation for parallel safety; predecessor context via injection.
            fork_thread_id = thread_id  # Default to main thread

            if loop_state is not None and loop_state.current_decision is not None:
                # Re-dispatch of a previously-run step (guided retry,
                # eval-boundary reset): re-enter its prior fork thread so
                # historical tool calls and session history carry over.
                # First dispatches have no prior thread entry, so this is a
                # no-op for them (Condition A linear inheritance still applies
                # inside _select_thread_for_step).
                reuse = reuse_prior_thread or bool(
                    loop_state.step_thread_ids.get(step.id)
                    and loop_state.step_dispatch_counts.get(step.id, 0) > 0
                )
                fork_thread_id = _select_thread_for_step(
                    step=step,
                    main_thread_id=thread_id,
                    decision=loop_state.current_decision,
                    loop_state=loop_state,
                    is_clarification_resume=resume_payload_for_step is not None,
                    reuse_prior_thread=reuse,
                )
                loop_state.step_thread_ids[step.id] = fork_thread_id

            # A re-dispatch can reuse this thread, so drop the tool-optimization
            # state it left behind — otherwise the dedup cache and read-thrash
            # streak serve the prior attempt's lookups.
            init_tool_reuse_scope(f"{fork_thread_id}:")

            configurable: dict[str, Any] = {
                "thread_id": fork_thread_id,
                "soothe_step_expected_output": step.expected_output,
            }
            if workspace:
                configurable["workspace"] = workspace
            # Loop-scoped tool-approval allowlist — read by the
            # `AutoModeMiddleware` inline gate (RFC-634) so an
            # already-approved command (exact signature OR safety rule) does
            # not re-interrupt; the tool executes silently on the next hop.
            if (
                self._clarification_loop_state_view is not None
                and self._clarification_loop_state_view.tool_approval_allowlist
            ):
                configurable["tool_approval_allowlist"] = list(
                    self._clarification_loop_state_view.tool_approval_allowlist
                )
            # soothe_config is read by the nano filesystem middleware
            # (soothe_nano/middleware/filesystem.py) for virtual-mode and
            # max-file-size configuration on the step thread.
            if self._config is not None:
                configurable["soothe_config"] = self._config
            from soothe.sloop.utils.config_keys import (
                SOOTHE_DECOMPOSE_STEP_ID_KEY,
                SOOTHE_EVAL_STEP_ID_KEY,
                SOOTHE_INTERACTION_MODE_KEY,
                SOOTHE_IS_DAG_ROOT_KEY,
                SOOTHE_MAX_BRANCH_ROOT_KEY,
                SOOTHE_STEP_DESCRIPTION_KEY,
                SOOTHE_TASK_COMPLEXITY_KEY,
                SOOTHE_USER_GOAL_KEY,
            )

            configurable[SOOTHE_DECOMPOSE_STEP_ID_KEY] = step.id
            # Step description + user goal for the TypeSafe (JEV) finish-vs-split
            # decision in DecomposeTaskMiddleware.
            configurable[SOOTHE_STEP_DESCRIPTION_KEY] = step.full_description or step.description
            if loop_state is not None:
                _user_goal_text = resolve_user_request(loop_state)
                if _user_goal_text:
                    configurable[SOOTHE_USER_GOAL_KEY] = _user_goal_text
            if self._config is not None:
                try:
                    configurable[SOOTHE_MAX_BRANCH_ROOT_KEY] = int(
                        self._config.agent.loop.decompose.max_branch_root
                    )
                except (AttributeError, TypeError, ValueError):
                    pass
            # Live-read interaction_mode so a mid-wave hot-swap (e.g. bypass)
            # is picked up by steps queued in the current wave — not just the
            # next execute node invocation. Falls back to the construction
            # snapshot when no provider is wired (headless/test paths).
            live_interaction_mode = self._interaction_mode
            if self._interaction_mode_provider is not None:
                live_interaction_mode = self._interaction_mode_provider()
            if live_interaction_mode:
                configurable[SOOTHE_INTERACTION_MODE_KEY] = live_interaction_mode
            # RFC-634: clarification mode + human attachment for the
            # AutoModeMiddleware inline tool-approval gate.
            if self._clarification_mode:
                from soothe.sloop.utils.config_keys import (
                    SOOTHE_CLARIFICATION_MODE_KEY,
                    SOOTHE_HUMAN_ATTACHED_KEY,
                )

                configurable[SOOTHE_CLARIFICATION_MODE_KEY] = self._clarification_mode
                configurable[SOOTHE_HUMAN_ATTACHED_KEY] = self._human_attached
            # RFC-635: per-step LoopStateView + loop id for the
            # AskUserGateMiddleware inline veritas fast path (context parity
            # with the station's veritas call).
            if self._clarification_loop_state_view is not None:
                configurable[SOOTHE_VERITAS_LOOP_VIEW_KEY] = self._clarification_loop_state_view
            if self._loop_id:
                configurable[SOOTHE_VERITAS_LOOP_ID_KEY] = self._loop_id
            if step.kind == "eval":
                configurable[SOOTHE_EVAL_STEP_ID_KEY] = step.id
            # Propagate forced complexity + root flag so DecomposeTaskMiddleware
            # can apply a soft parallelization nudge on complex root steps
            # (language-independent semantic signal — no keyword matching).
            if step.is_dag_root:
                configurable[SOOTHE_IS_DAG_ROOT_KEY] = True
            if loop_state is not None:
                routing = getattr(loop_state, "routing_classification", None)
                forced_complexity = getattr(routing, "task_complexity", None)
                if forced_complexity is not None:
                    configurable[SOOTHE_TASK_COMPLEXITY_KEY] = str(
                        getattr(forced_complexity, "value", forced_complexity)
                    )
            from soothe.sloop.decompose.runtime import bind_decompose_runtime

            decompose_tokens = bind_decompose_runtime(
                step_id=step.id,
                sink=step_proposals,
                step_kind=step.kind,
                verdict_sink=step_verdicts if step.kind == "eval" else None,
                clarification_sink=step_clarifications if step.kind == "eval" else None,
                verdict_seed=(
                    loop_state.step_jev_verdicts.get(step.id) if loop_state is not None else None
                ),
            )
            # Pass current_decision for middleware to inject agent loop output contract
            # when available on `loop_state`; parallel branches
            # may still omit it here because middleware reads configurable elsewhere.
            config: dict[str, Any] = {"configurable": configurable}
            if self._config is not None:
                config = self._executor_langfuse_merge_for_stream(config, thread_id=fork_thread_id)

            # Clarification resume re-enters a checkpoint that the graph
            # runtime may have mutated externally (`Command(resume=...)`
            # writes the answer message); drop the cached id set so the
            # read below reflects the current state.
            checkpoint_message_ids = await self._checkpoint_message_ids_for_dispatch(
                fork_thread_id, resume_invalidation=resume_payload_for_step is not None
            )

            # Build graph input: preamble + Slice A (cross-goal) + Slice B (intra-goal deps) + envelope.
            graph_input_messages: list[BaseMessage] = []
            cross_goal_projected = False
            if (
                step.kind != "eval"
                and loop_state is not None
                and loop_state.current_decision is not None
            ):
                from soothe.sloop.context_projection import LoopContextProjector, ProjectionSpec

                projector = LoopContextProjector(self._config)
                projected = projector.project(
                    await loop_state.get_loop_messages(),
                    ProjectionSpec(
                        phase="execute",
                        state=loop_state,
                        step=step,
                        decision=loop_state.current_decision,
                        checkpoint=self._checkpoint,
                        checkpoint_message_ids=checkpoint_message_ids,
                    ),
                )
                graph_input_messages.extend(projected.messages)
                cross_goal_projected = projected.cross_goal_projected
                predecessor_projected = projected.predecessor_projected
            else:
                predecessor_projected = False

            envelope = self._compose_execute_step_envelope(
                step,
                loop_state=loop_state,
                cross_goal_projected=cross_goal_projected,
                predecessor_projected=predecessor_projected,
            )
            logger.debug("[Human Message] %s", log_preview(envelope, chars=150))
            from uuid import uuid4

            human_msg = LoopHumanMessage(
                content=envelope,
                thread_id=thread_id,
                iteration=None,
                goal_summary=None,
                workspace=workspace,
                phase="execute_step",
                id=str(uuid4()),
            )
            envelope_human_id = human_msg.id
            graph_input_messages.append(human_msg)
            skill_activation = self._seed_skill_activation(loop_state) if loop_state else None
            mcp_state = self._seed_mcp_state(loop_state) if loop_state else None
            tool_activation = self._seed_tool_activation(loop_state) if loop_state else None

            max_action_retries = self._execute_action_retry_max()
            action_retries_done = 0
            max_dispatch_retries = self._dispatch_retry_max()
            dispatch_retries_done = 0

            # Consume pending guided-retry guidance (written by the circuit
            # breaker on a deterministic stall). Prepend as a human message so
            # the model sees why the prior approach stalled.
            guided_msg: str | None = None
            if loop_state is not None:
                guided_msg = loop_state.step_guided_retry_messages.pop(step.id, None)
            if guided_msg:
                logger.info(
                    "[Execute] step %s consuming guided-retry guidance",
                    step.id,
                )
                graph_input_messages.insert(
                    0,
                    LoopHumanMessage(
                        content=guided_msg,
                        thread_id=thread_id,
                        iteration=None,
                        goal_summary=None,
                        workspace=workspace,
                        phase="execute_step",
                    ),
                )

            stream_input_messages: list[Any] = graph_input_messages

            todo_continuation: TodoContinuation | None = None
            if resume_payload_for_step is not None:

                def _todo_continuation_input(todos: list[dict[str, Any]]) -> dict[str, Any]:
                    message = LoopHumanMessage(
                        content=(
                            f"{TODO_CONTINUATION_USER_HINT}\n{format_unfinished_todos(todos)}"
                        ),
                        thread_id=thread_id,
                        iteration=None,
                        goal_summary=None,
                        workspace=workspace,
                        phase="execute_step",
                        id=str(uuid4()),
                    )
                    return self._execute_graph_input([message], workspace=workspace)

                todo_continuation = TodoContinuation(
                    todos_provider=lambda: self._thread_todos(fork_thread_id),
                    input_builder=_todo_continuation_input,
                    max_hops=self._todo_continuation_max(),
                )

            subgraph_tool_call_count = 0
            delegate_final = ""
            stream_outcomes: list[ToolOutcome] = []
            has_tool_error = False
            execution_metrics: dict[str, int] = {}

            while True:
                # Gate concurrent LLM streams across parallel steps.
                slot_acquired = False
                if self._llm_stream_semaphore is not None:
                    await self._llm_stream_semaphore.acquire()
                    slot_acquired = True
                try:
                    stream = self._resumable_stream(
                        self._execute_graph_input(
                            stream_input_messages,
                            routing_classification=routing_classification,
                            workspace=workspace,
                            continue_loop_mode=continue_loop_mode,
                            skill_activation=skill_activation,
                            mcp_state=mcp_state,
                            tool_activation=tool_activation,
                        ),
                        config,
                        detector=self._clarification_detector,
                        capture=self._clarification_capture,
                        loop_state_view=self._clarification_loop_state_view,
                        origin_node=ORIGIN_EXECUTE,
                        resume_answer_payload=resume_payload_for_step,
                        step_id=step.id,  # for heartbeat correlation + capture
                        step_description=step.full_description or step.description,
                        step_start_perf=start,
                        dispatch_attempt=dispatch_retries_done,
                        capture_state=capture_state,
                        todo_continuation=todo_continuation,
                    )

                    pass_output = ""
                    pass_main_tool_call_count = 0
                    pass_subgraph_tool_call_count = 0
                    pass_messages: list[BaseMessage] = []
                    pass_delegate_final = ""
                    pass_stream_outcomes: list[ToolOutcome] = []
                    pass_has_tool_error = False
                    pass_execution_metrics: dict[str, int] = {}
                    pass_latest_todos: list[dict[str, Any]] | None = None

                    # Token-budget auto-continuation: when the LLM hits
                    # max_tokens mid-turn, inject a 'continue' nudge and
                    # re-dispatch the stream so long-form output completes
                    # across multiple hops. Diminishing-returns detection
                    # stops continuation when a hop produces too few tokens.
                    continuation_count = 0
                    last_delta_tokens = 0
                    cont_accumulated_output = ""
                    cont_accumulated_messages: list[BaseMessage] = []
                    cont_accumulated_outcomes: list[ToolOutcome] = []
                    cont_accumulated_delegate = ""
                    cont_max = self._token_continuation_max()
                    cont_min_delta = self._token_continuation_min_delta()
                    cont_enabled = self._token_continuation_enabled() and cont_max > 0

                    current_stream = stream
                    current_stream_input = stream_input_messages
                    while True:
                        async for chunk in self._collect_stream(
                            current_stream,
                            budget=budget,
                            step_id=step.id,
                            step_description=step.description,
                            pre_streamed_message_ids=checkpoint_message_ids,
                            dispatch_attempt=dispatch_retries_done,
                        ):
                            if chunk.event is not None:
                                _fan_out_event(events, chunk.event, live_event_queue)
                            elif chunk.output is not None:
                                pass_output = chunk.output
                                # Continuation hops re-enter the collector, so
                                # counts accumulate instead of being replaced.
                                pass_main_tool_call_count += chunk.main_tool_count
                                pass_subgraph_tool_call_count += chunk.subgraph_tool_count
                                pass_messages = list(chunk.messages)
                                pass_delegate_final = chunk.delegate_final
                                pass_stream_outcomes = list(chunk.outcomes)
                                pass_has_tool_error = chunk.has_error
                                pass_execution_metrics = dict(chunk.execution_metrics)
                                tool_payload_lines |= chunk.tool_payload_lines
                                if chunk.latest_todos is not None:
                                    pass_latest_todos = list(chunk.latest_todos)

                        # Accumulate across continuation hops.
                        if continuation_count == 0:
                            cont_accumulated_output = pass_output
                            cont_accumulated_messages = list(pass_messages)
                            cont_accumulated_outcomes = list(pass_stream_outcomes)
                            cont_accumulated_delegate = pass_delegate_final
                        else:
                            if pass_output:
                                cont_accumulated_output = (
                                    cont_accumulated_output + pass_output
                                    if cont_accumulated_output
                                    else pass_output
                                )
                            cont_accumulated_messages.extend(pass_messages)
                            cont_accumulated_outcomes.extend(pass_stream_outcomes)
                            if pass_delegate_final:
                                cont_accumulated_delegate = (
                                    cont_accumulated_delegate + "\n\n" + pass_delegate_final
                                )

                        # Check for max_tokens truncation and decide whether
                        # to continue.
                        if not cont_enabled or budget.hit_tool_budget:
                            break
                        truncated, hop_tokens = self._detect_max_tokens_truncation(pass_messages)
                        if not truncated:
                            break
                        if continuation_count >= cont_max:
                            logger.info(
                                "[Execute] step %s max_tokens continuation "
                                "limit reached (%d/%d); stopping",
                                step.id,
                                continuation_count,
                                cont_max,
                            )
                            break
                        # Diminishing-returns: after 3+ continuations, stop
                        # when a hop produced fewer than min_delta tokens.
                        if continuation_count >= 3 and hop_tokens < cont_min_delta:
                            logger.info(
                                "[Execute] step %s max_tokens continuation "
                                "diminishing returns (hop %d: %d tokens < %d "
                                "min); stopping",
                                step.id,
                                continuation_count,
                                hop_tokens,
                                cont_min_delta,
                            )
                            break
                        last_delta_tokens = hop_tokens
                        continuation_count += 1
                        logger.info(
                            "[Execute] step %s max_tokens truncation detected "
                            "(hop %d: %d tokens); injecting continue nudge",
                            step.id,
                            continuation_count,
                            hop_tokens,
                        )
                        # Inject a 'continue' HumanMessage so the model
                        # resumes generating from where it left off. The
                        # LangGraph checkpoint preserves prior context.
                        continue_msg = LoopHumanMessage(
                            content="continue",
                            thread_id=thread_id,
                            iteration=None,
                            goal_summary=None,
                            workspace=workspace,
                            phase="execute_step",
                        )
                        current_stream_input = [continue_msg]
                        current_stream = self._resumable_stream(
                            self._execute_graph_input(
                                current_stream_input,
                                routing_classification=routing_classification,
                                workspace=workspace,
                                continue_loop_mode=continue_loop_mode,
                                skill_activation=skill_activation,
                                mcp_state=mcp_state,
                                tool_activation=tool_activation,
                            ),
                            config,
                            detector=self._clarification_detector,
                            capture=self._clarification_capture,
                            loop_state_view=self._clarification_loop_state_view,
                            origin_node=ORIGIN_EXECUTE,
                            resume_answer_payload=resume_payload_for_step,
                            step_id=step.id,
                            step_description=step.full_description or step.description,
                            step_start_perf=start,
                            dispatch_attempt=dispatch_retries_done,
                            capture_state=capture_state,
                            todo_continuation=todo_continuation,
                        )

                    # Merge accumulated continuation results into the pass
                    # variables so downstream code sees the full output.
                    if continuation_count > 0:
                        pass_output = cont_accumulated_output
                        pass_messages = cont_accumulated_messages
                        pass_stream_outcomes = cont_accumulated_outcomes
                        pass_delegate_final = cont_accumulated_delegate
                        pass_execution_metrics["token_continuation_count"] = continuation_count
                        pass_execution_metrics["token_continuation_last_delta"] = last_delta_tokens
                except DispatchTimeoutError as exc:
                    if dispatch_retries_done >= max_dispatch_retries:
                        raise
                    dispatch_retries_done += 1
                    _fan_out_event(
                        events,
                        _dispatch_retry_stream_event(
                            step.id,
                            dispatch_retries_done,
                            max_dispatch_retries + 1,
                            exc.timeout_seconds,
                        ),
                        live_event_queue,
                    )
                    # Inter-retry backoff sleep: give the provider/network time
                    # to recover from transient stalls before re-dispatching.
                    # Scaled to dispatch_idle_seconds so tests with tiny idle
                    # thresholds don't block; production values (240s) yield
                    # real recovery time. Jitter prevents thundering herd on
                    # parallel step retries hitting the same provider.
                    base_idle = self._dispatch_idle_seconds()
                    backoff_sleep = min(
                        30.0,
                        base_idle * 0.1 * (2.0**dispatch_retries_done),
                    ) + random.uniform(0, min(1.0, base_idle))
                    logger.warning(
                        "[Execute] step %s stream stalled, retrying "
                        "(dispatch retry %d/%d, idle=%.0fs, backoff=%.1fs)",
                        step.id,
                        dispatch_retries_done,
                        max_dispatch_retries,
                        self._idle_deadline(dispatch_retries_done),
                        backoff_sleep,
                    )
                    if backoff_sleep > 0:
                        await asyncio.sleep(backoff_sleep)
                    # Reuse the same input — the LangGraph checkpoint has
                    # prior tool results so the LLM resumes from there.
                    stream_input_messages = graph_input_messages
                    continue
                finally:
                    if slot_acquired and self._llm_stream_semaphore is not None:
                        self._llm_stream_semaphore.release()

                output = pass_output
                main_tool_call_count = pass_main_tool_call_count
                subgraph_tool_call_count = pass_subgraph_tool_call_count
                if pass_delegate_final:
                    delegate_final = pass_delegate_final

                # Persist the step's latest todo plan so an interrupt digest
                # can surface in-flight work even when no step has closed.
                if pass_latest_todos and loop_state is not None:
                    loop_state.step_todo_snapshots[step.id] = pass_latest_todos

                if action_retries_done > 0:
                    # Retry pass replaces prior evidence with the latest attempt.
                    messages = list(pass_messages)
                    stream_outcomes = list(pass_stream_outcomes)
                    has_tool_error = pass_has_tool_error
                    execution_metrics = dict(pass_execution_metrics)
                else:
                    messages.extend(pass_messages)
                    stream_outcomes.extend(pass_stream_outcomes)
                    has_tool_error = has_tool_error or pass_has_tool_error
                    execution_metrics = _merge_int_metrics(
                        execution_metrics,
                        pass_execution_metrics,
                    )

                # A captured clarification (tool_approval / ask_user) pauses the
                # step — it resumes after the user answers. Skip the deliverable
                # gate LLM assess and retry loop: the step is not complete yet,
                # so any completion LLM call now is wasted cost on stale input.
                # IG-846: per-step capture — a sibling's ticket at the shared
                # inbox head does not pause this step's deliverable assessment.
                if _step_paused():
                    break

                pass_final_ai = self._final_hop_text(pass_messages)
                if step_has_deliverable_gate(step):
                    deliverable_verdict = await evaluate_step_deliverable(
                        spec=resolve_step_deliverable_spec(step),  # type: ignore[arg-type]
                        step_description=step.description,
                        final_ai_text=pass_final_ai,
                        main_tool_call_count=pass_main_tool_call_count,
                        stream_outcomes=pass_stream_outcomes,
                        all_tools_failed=no_tool_succeeded(pass_stream_outcomes),
                        hit_tool_budget=budget.hit_tool_budget,
                        min_answer_chars=self._execute_min_answer_chars(),
                        assess_mode=self._execute_deliverable_assess_mode(),  # type: ignore[arg-type]
                        fast_model=self._fast_model,
                        soothe_config=self._config,
                        goal_trace=self._goal_trace,
                    )
                else:
                    deliverable_verdict = StepDeliverableVerdict(complete=True)

                if action_retries_done >= max_action_retries:
                    break
                if deliverable_verdict.complete or budget.hit_tool_budget:
                    break

                action_retries_done += 1
                retry_instruction = (deliverable_verdict.retry_instruction or "").strip()
                if not retry_instruction:
                    retry_instruction = (
                        "Answer the user directly using available tool output when needed."
                    )
                logger.info(
                    "[Execute] action retry %d/%d for step %s (deliverable=%s)",
                    action_retries_done,
                    max_action_retries,
                    step.id,
                    deliverable_verdict.failure_mode.value,
                )
                stream_input_messages = [
                    LoopHumanMessage(
                        content=retry_instruction,
                        thread_id=thread_id,
                        iteration=None,
                        goal_summary=None,
                        workspace=workspace,
                        phase="execute_step",
                    )
                ]

            # IG-846: duration is step-scoped. A paused segment records its own
            # active time only (the snapshot must stay segment-local so merged
            # segment evidence never double-counts); a completed step adds its
            # persisted pause segments once. Park waiting time never counts.
            step_paused = _step_paused()
            segment_active_ms = int((time.perf_counter() - start) * 1000)
            duration_ms = (
                segment_active_ms if step_paused else segment_active_ms + prior_segments_ms
            )
            human_core_agent_message_id: str | None = envelope_human_id
            ai_core_agent_message_id: str | None = None
            from soothe.sloop.utils.ledger_message_dedup import (
                collect_core_agent_message_ids,
                extract_execute_turn_core_agent_message_ids,
            )

            # RFC-105: Snapshot skill_activation from graph state back into LoopState
            # Only call aget_state when checkpointer is configured.
            # Without checkpointer, skill_activation lives in LoopState via middleware hooks.
            if (
                loop_state is not None
                and getattr(self.core_agent, "can_read_graph_state", None) is True
            ):
                graph_state = await self._aget_graph_state(
                    graph_config={"configurable": {"thread_id": fork_thread_id}},
                )
                values = getattr(graph_state, "values", None)
                if graph_state and isinstance(values, dict):
                    self._snapshot_skill_activation(values, loop_state)
                    self._snapshot_mcp_state(values, loop_state)
                    self._snapshot_tool_activation(values, loop_state)
                    human_core_agent_message_id, ai_core_agent_message_id = (
                        extract_execute_turn_core_agent_message_ids(
                            graph_messages=list(values.get("messages") or []),
                            stream_ai_messages=messages,
                            envelope_human_id=envelope_human_id,
                        )
                    )
                    # This read already materialized the thread's current
                    # messages; refresh the per-thread id cache from it so
                    # the next dispatch on this thread skips the pre-stream
                    # checkpoint read. Replacing (not unioning) keeps the
                    # cache exact if the checkpoint shrank.
                    self._thread_message_ids[fork_thread_id] = collect_core_agent_message_ids(
                        list(values.get("messages") or [])
                    )

                # Clear skill_context after first execute wave — body now lives in
                # system prompt <SKILL_CONTEXT> via progressive loading (RFC-105).
                if loop_state.skill_context:
                    loop_state.skill_context = None

            if ai_core_agent_message_id is None and messages:
                _, ai_core_agent_message_id = extract_execute_turn_core_agent_message_ids(
                    graph_messages=None,
                    stream_ai_messages=messages,
                    envelope_human_id=envelope_human_id,
                )

            # Note: tool_call_ids are now in unified format within messages chunks
            # No separate binding events needed (simplified design)

            # IG-845: resolve the canonical final assistant text once, before
            # evidence is recorded, so outcome evidence and the close
            # assessment read the final answer rather than raw stream buffers.
            final_assistant_text = self._resolve_final_assistant_text(
                messages=messages,
                output=output,
                hit_tool_budget=budget.hit_tool_budget,
                tool_payload_lines=frozenset(tool_payload_lines),
            )
            primary_outcome = self._build_outcome(
                outcomes=stream_outcomes,
                output=output,
                hit_tool_budget=budget.hit_tool_budget,
                hit_identical_repeat=budget.hit_identical_repeat,
                step_id=step.id,
            )
            if budget.cut_pending_tool_calls:
                primary_outcome["budget_cut_pending_tool_calls"] = list(
                    budget.cut_pending_tool_calls
                )
                logger.warning(
                    "Step %s stream cut with %d unanswered tool call(s): %s",
                    step.id,
                    len(budget.cut_pending_tool_calls),
                    ", ".join(budget.cut_pending_tool_calls),
                )
            if execution_metrics:
                primary_outcome["execution_metrics"] = {
                    k: int(v) for k, v in execution_metrics.items()
                }

            # Add CoreAgent input/output evidence
            primary_outcome["step_input"] = envelope  # HumanMessage content sent to CoreAgent
            primary_outcome["output_summary"] = create_output_summary(output)  # Truncated findings
            if final_assistant_text:
                primary_outcome["final_answer"] = final_assistant_text[:_FINAL_ANSWER_OUTCOME_CAP]
            # Tail of the pre-final-hop AI text: report-validation context for
            # the goal-completion self-containedness check (loop ad0a).
            prior_ai = self._prior_hop_text(messages)
            if prior_ai:
                primary_outcome["prior_ai_output"] = prior_ai[-_PRIOR_AI_OUTPUT_CAP:]
            # Compute captured_clarification early — it gates both the close-report
            # LLM call below and the step-success logic. A captured clarification
            # (tool_approval / ask_user) pauses the step; completion-assessment LLM
            # calls are skipped because the step resumes after the user answers.
            # IG-846: per-step capture — a sibling's pending ticket at the
            # shared inbox head no longer classifies this step as paused;
            # this step's own capture (flag) or own pending entry does.
            captured_clarification = step_paused

            # Step success: fail when every tool call errored OR the step produced
            # no meaningful output (model failure / blocked API key → empty stream).
            # A captured ask_user interrupt means the step is awaiting the user,
            # not failed — the empty-output guard does not apply in that case
            # because the step resumes after the user answers.
            all_tools_failed = no_tool_succeeded(stream_outcomes)
            # Detect model-failure pattern: no tools called, no messages, no
            # meaningful text output. This catches the case where
            # MultiModelChatModel raised RuntimeError("all models in pool
            # failed") and LangGraph swallowed it as an empty stream.
            _min_output_chars = self._execute_min_answer_chars() if self._config else 50
            has_meaningful_output = (
                main_tool_call_count > 0
                or bool(messages)
                or len(output.strip()) >= _min_output_chars
            )
            # When there are zero tool outcomes, all_tools_failed is True
            # (by design — nothing succeeded). But a text-only response with
            # meaningful content is still a valid step completion (the model
            # answered directly without tools). Only fail when there's no
            # meaningful output at all.
            if not stream_outcomes and has_meaningful_output:
                all_tools_failed = False
            step_success = (not all_tools_failed or captured_clarification) and (
                captured_clarification or has_meaningful_output
            )

            # A successful toolless reply has no tool outcomes or deferred work
            # to assess, and ROOT_EVAL skips Eval for this shape — the close
            # assessment would only add an LLM round trip on conversational turns.
            toolless_success = (
                step_success and main_tool_call_count == 0 and subgraph_tool_call_count == 0
            )
            if step.kind == "action" and not captured_clarification and not toolless_success:
                from soothe.sloop.eval.step_close_report import (
                    accumulate_segment_evidence,
                    assess_step_close,
                )

                # IG-843: merge the pause-segment snapshots so a clarification
                # pause does not erase the paused segment's work from the
                # report (loop 9ed4: the resumed segment closed with only an
                # answer echo and 263 prior tools vanished from the report).
                segment_evidence = accumulate_segment_evidence(
                    list(self._pause_executions_by_step.get(step.id, ())),
                    current_tool_calls=main_tool_call_count,
                    current_subgraph_tool_calls=subgraph_tool_call_count,
                )
                close_report = await assess_step_close(
                    fast_model=self._fast_model,
                    user_goal=resolve_user_request(loop_state) if loop_state is not None else "",
                    step_description=step.full_description or step.description,
                    final_output=final_assistant_text or output,
                    outcome_summary=primary_outcome,
                    soothe_config=self._config,
                    goal_trace=self._goal_trace,
                    segment_evidence=segment_evidence,
                )
                primary_outcome["step_close_report"] = close_report.model_dump()
            step_error: str | None = None
            step_error_type: (
                Literal["execution", "tool", "timeout", "policy", "unknown", "fatal"] | None
            ) = None
            if not step_success and not captured_clarification and not stream_outcomes:
                # Empty-outcome failure: the model produced no tool calls and
                # no meaningful output. This is a model failure (e.g. blocked
                # API key → RuntimeError swallowed by LangGraph → empty stream),
                # not a tool failure.
                step_error = "Step produced no output or tool calls (possible model failure)"
                step_error_type = "execution"
                logger.warning(
                    "Step %s failed: no meaningful output (main_tools=%d, "
                    "output_len=%d, messages=%d) in %dms — model may have failed",
                    step.id,
                    main_tool_call_count,
                    len(output),
                    len(messages),
                    duration_ms,
                )
            elif all_tools_failed and not captured_clarification:
                step_error = _first_tool_error(stream_outcomes) or "All tool calls failed"
                step_error_type = "tool"
                logger.warning(
                    "Step %s failed: all %d tool call(s) returned errors in %dms",
                    step.id,
                    len(stream_outcomes),
                    duration_ms,
                )
            elif not step_success and not captured_clarification:
                step_error = "Step produced no output or tool calls (possible model failure)"
                step_error_type = "execution"
                logger.warning(
                    "Step %s failed: no meaningful output (main_tools=%d, "
                    "output_len=%d, messages=%d) in %dms — model may have failed",
                    step.id,
                    main_tool_call_count,
                    len(output),
                    len(messages),
                    duration_ms,
                )
            elif all_tools_failed and captured_clarification:
                logger.info(
                    "Step %s awaiting user clarification after %d tool error(s) in %dms",
                    step.id,
                    len(stream_outcomes),
                    duration_ms,
                )
            elif has_tool_error and not captured_clarification:
                step_error = _first_tool_error(stream_outcomes)
                logger.warning(
                    "Step %s completed with recoverable tool errors in %dms "
                    "(main_tools=%d, subgraph_tools=%d)",
                    step.id,
                    duration_ms,
                    main_tool_call_count,
                    subgraph_tool_call_count,
                )
            elif captured_clarification:
                # IG-846: a pause is progress, not a failure — tool errors
                # stay in the outcome's recoverable-error list and the
                # guided-retry signature, never on the persisted error field.
                logger.info(
                    "Step %s paused awaiting clarification in %dms "
                    "(main_tools=%d, subgraph_tools=%d)",
                    step.id,
                    duration_ms,
                    main_tool_call_count,
                    subgraph_tool_call_count,
                )
            else:
                logger.info(
                    "Step %s completed successfully in %dms (main_tools=%d, subgraph_tools=%d, subagent_cap_hit=%s, tool_budget_hit=%s, identical_repeat_hit=%s)",
                    step.id,
                    duration_ms,
                    main_tool_call_count,
                    subgraph_tool_call_count,
                    budget.hit_subagent_cap,
                    budget.hit_tool_budget,
                    budget.hit_identical_repeat,
                )
            if execution_metrics:
                logger.debug(
                    "[ExecuteMetrics] step=%s metrics=%s",
                    step.id,
                    execution_metrics,
                )

            # RFC-905 fail-safe: when an Eval step's LLM emits decomposition
            # subtasks as text/JSON instead of calling the coverage_verdict tool,
            # recover the proposal from the final assistant text so RECONCILE
            # can still commit the children.
            if step.kind == "eval" and not step_proposals and messages:
                final_ai_text = self._final_hop_text(
                    messages,
                )
                if final_ai_text:
                    from soothe.sloop.eval.text_recovery import (
                        recover_proposals_from_text,
                    )

                    recovered = recover_proposals_from_text(
                        final_ai_text,
                        parent_step_id=step.id,
                    )
                    if recovered:
                        logger.info(
                            "[decompose] text recovery: recovered %d "
                            "proposal(s) from eval step %s final text "
                            "(ai_text_len=%d)",
                            len(recovered),
                            step.id,
                            len(final_ai_text),
                        )
                        step_proposals.extend(recovered)
                    else:
                        logger.debug(
                            "[decompose] text recovery: no proposals "
                            "recoverable from eval step %s (ai_text_len=%d)",
                            step.id,
                            len(final_ai_text),
                        )

            # IG-780: drain the structured coverage verdict queued by the
            # coverage_verdict tool onto the step outcome so ROOT_EVAL can read
            # it without a StepNode schema change. Last verdict wins; a missing
            # verdict (prose leakage) forces a re-audit round at ROOT_EVAL.
            if step.kind == "eval" and step_verdicts:
                primary_outcome["coverage_verdict"] = step_verdicts[-1]
            if step.kind == "eval" and step.coverage_evidence_fingerprint:
                # Boundary evidence the Eval round audited, stamped by ROOT_EVAL
                # so the next boundary can detect stagnation.
                primary_outcome["evidence_fingerprint"] = step.coverage_evidence_fingerprint

            # Consecutive-empty-completion watchdog: track steps that "complete"
            # with zero tools and minimal output. After N consecutive empties,
            # force-fail the step. This catches model-failure loops where each
            # invocation produces a few truncated tokens (e.g. blocked API key
            # → RuntimeError swallowed by LangGraph → empty stream) but the step
            # is marked success=True because no tool *failed* (none were called).
            if (
                loop_state is not None
                and not captured_clarification
                and step_success
                and main_tool_call_count == 0
                and len(output.strip()) < self._EMPTY_OUTPUT_MIN_CHARS
            ):
                empty_count = loop_state.step_consecutive_empty.get(step.id, 0) + 1
                loop_state.step_consecutive_empty[step.id] = empty_count
                max_empty = self._max_consecutive_empty()
                if empty_count >= max_empty:
                    logger.error(
                        "[Execute] step %s completed with no tools and minimal "
                        "output %d consecutive times; force-failing (max=%d)",
                        step.id,
                        empty_count,
                        max_empty,
                    )
                    step_success = False
                    step_error = (
                        f"Step produced no meaningful output or tool calls "
                        f"in {empty_count} consecutive completions (watchdog)"
                    )
                    step_error_type = "fatal"
                    primary_outcome["watchdog"] = {
                        "type": "consecutive_empty_completion",
                        "count": empty_count,
                    }
                else:
                    logger.warning(
                        "[Execute] step %s completed with no tools and minimal "
                        "output (%d/%d consecutive empties)",
                        step.id,
                        empty_count,
                        max_empty,
                    )
            elif (
                loop_state is not None
                and step_success
                and (
                    main_tool_call_count > 0 or len(output.strip()) >= self._EMPTY_OUTPUT_MIN_CHARS
                )
            ):
                # Reset counter on a meaningful completion.
                loop_state.step_consecutive_empty.pop(step.id, None)

            # Breaker bookkeeping: only unproductive dispatches accumulate.
            # Success and pauses with tool progress reset the count (a resume
            # after an approval/ask interrupt is not a retry); unproductive
            # pauses and failures record a failure mode for guided retry.
            if loop_state is not None:
                # Tool spend is cumulative over the goal run, so a re-dispatch
                # draws down the step's budget instead of refilling it.
                loop_state.step_tool_calls_spent[step.id] = (
                    loop_state.step_tool_calls_spent.get(step.id, 0) + budget.tool_call_count
                )
                if step_success and not captured_clarification:
                    loop_state.step_dispatch_counts.pop(step.id, None)
                    loop_state.step_failure_modes.pop(step.id, None)
                    loop_state.step_guided_retry_done.pop(step.id, None)
                elif captured_clarification and (main_tool_call_count > 0 and not all_tools_failed):
                    loop_state.step_dispatch_counts.pop(step.id, None)
                    loop_state.step_failure_modes.pop(step.id, None)
                elif captured_clarification:
                    # Fix 4: A clarification pause with zero tools and minimal
                    # output is a "clarification reroute" — the step was
                    # re-dispatched and immediately hit a stale interrupt from
                    # the relay inbox. This is not real progress and should NOT
                    # count toward the circuit breaker. Reset the dispatch
                    # count so rapid empty re-dispatches don't trip the breaker.
                    if (
                        main_tool_call_count == 0
                        and len(output.strip()) < self._EMPTY_OUTPUT_MIN_CHARS
                    ):
                        loop_state.step_dispatch_counts.pop(step.id, None)
                        logger.debug(
                            "[Execute] step %s paused on clarification with 0 tools; "
                            "reset dispatch count (not real progress)",
                            step.id,
                        )
                    pause_error = step_error or (
                        _first_tool_error(stream_outcomes) if stream_outcomes else None
                    )
                    loop_state.step_failure_modes[step.id] = failure_mode_signature(
                        step_error=pause_error,
                        step_error_type=step_error_type,
                        tool_call_count=main_tool_call_count,
                        had_recoverable_tool_errors=has_tool_error,
                        outcome=primary_outcome,
                    )
                else:
                    fm = failure_mode_signature(
                        step_error=step_error,
                        step_error_type=step_error_type,
                        tool_call_count=main_tool_call_count,
                        had_recoverable_tool_errors=bool(has_tool_error and step_success),
                        outcome=primary_outcome,
                    )
                    loop_state.step_failure_modes[step.id] = fm

            step_occupancy_tokens, step_context_pct = self._step_context_metrics(messages)

            return _ExecuteStepResult(
                events=events,
                step_result=StepExecutionRecord(
                    step_id=step.id,
                    success=step_success,
                    outcome=primary_outcome,
                    error=step_error,
                    error_type=step_error_type,
                    duration_ms=duration_ms,
                    thread_id=thread_id,
                    tool_call_count=main_tool_call_count,
                    subgraph_tool_call_count=subgraph_tool_call_count,
                    subagent_task_completions=budget.subagent_task_completions,
                    hit_subagent_cap=budget.hit_subagent_cap,
                    hit_tool_budget=budget.hit_tool_budget,
                    hit_identical_repeat=budget.hit_identical_repeat,
                    had_recoverable_tool_errors=bool(
                        has_tool_error and step_success and not captured_clarification
                    ),
                    context_occupancy_tokens=step_occupancy_tokens,
                    context_percentage_consumed=step_context_pct,
                ),
                messages=messages,
                delegate_final=delegate_final,
                output=output,  # accumulated text for ledger fallback
                human_core_agent_message_id=human_core_agent_message_id,
                ai_core_agent_message_id=ai_core_agent_message_id,
                paused_by_clarification=captured_clarification,
                final_assistant_text=final_assistant_text,
                envelope=envelope,
            )

        except asyncio.CancelledError:
            segment_active_ms = int((time.perf_counter() - start) * 1000)
            duration_ms = (
                segment_active_ms if _step_paused() else segment_active_ms + prior_segments_ms
            )
            logger.info(
                "Step %s cancelled after %dms",
                step.id,
                duration_ms,
            )
            raise
        except GraphInterrupt:
            # A pause escaping the resume wrapper must reach the graph
            # runtime, not be recorded as a failed step.
            raise
        except Exception as e:
            segment_active_ms = int((time.perf_counter() - start) * 1000)
            duration_ms = (
                segment_active_ms if _step_paused() else segment_active_ms + prior_segments_ms
            )
            if isinstance(e, GraphRecursionError):
                warning_text = _graph_recursion_warning_text(e)
                logger.warning(
                    "Step %s hit recursion limit after %dms; "
                    "recording warning and continuing execution: %s",
                    step.id,
                    duration_ms,
                    warning_text,
                )
                return _ExecuteStepResult(
                    events=events,
                    step_result=StepExecutionRecord(
                        step_id=step.id,
                        success=True,
                        outcome={
                            "type": "graph_recursion_limit",
                            "warning": warning_text,
                        },
                        error=None,
                        error_type=None,
                        duration_ms=duration_ms,
                        thread_id=thread_id,
                        subagent_task_completions=0,
                        hit_subagent_cap=False,
                        hit_tool_budget=False,
                        hit_identical_repeat=False,
                    ),
                    messages=[],
                    delegate_final="",
                    output=warning_text,
                    final_assistant_text=(warning_text or "").strip(),
                    envelope=envelope,
                )
            if _is_transient_error(e):
                logger.warning(
                    "Step %s failed after %dms: %s",
                    step.id,
                    duration_ms,
                    _format_transient_error(e),
                )
            else:
                logger.exception(
                    "Step %s failed after %dms",
                    step.id,
                    duration_ms,
                )

            error_msg = extract_error_message(e, "Step execution failed")
            failed_outcome: dict[str, Any] = {"type": "error", "error": error_msg}
            if budget.cut_pending_tool_calls:
                failed_outcome["budget_cut_pending_tool_calls"] = list(
                    budget.cut_pending_tool_calls
                )
                logger.warning(
                    "Step %s failed after stream cut with %d unanswered tool call(s): %s",
                    step.id,
                    len(budget.cut_pending_tool_calls),
                    ", ".join(budget.cut_pending_tool_calls),
                )
            # Persist the full traceback so the crash site survives in the
            # step.completed event payload. ToolErrorGuardMiddleware converts
            # unhandled tool exceptions into error ToolMessages, so only
            # non-recoverable failures reach this branch.
            if not _is_transient_error(e) and not isinstance(e, GraphRecursionError):
                tb = traceback.format_exc()
                if tb and tb.strip():
                    error_msg = f"{error_msg}\n\n{tb}" if error_msg else tb.strip()

            # Record failure-mode signature so the circuit breaker can
            # attempt guided retry before tripping fatally.
            error_type = classify_error_severity(e)
            if loop_state is not None:
                loop_state.step_failure_modes[step.id] = failure_mode_signature(
                    step_error=error_msg,
                    step_error_type=error_type,
                    tool_call_count=main_tool_call_count,
                    had_recoverable_tool_errors=False,
                    outcome=failed_outcome,
                )

            step_occupancy_tokens, step_context_pct = self._step_context_metrics(messages)
            partial_final_assistant_text = self._resolve_final_assistant_text(
                messages=messages,
                output=output,
                hit_tool_budget=budget.hit_tool_budget,
                tool_payload_lines=frozenset(tool_payload_lines),
            )

            return _ExecuteStepResult(
                events=events,
                step_result=StepExecutionRecord(
                    step_id=step.id,
                    success=False,
                    outcome=failed_outcome,
                    error=error_msg,
                    error_type=error_type,
                    duration_ms=duration_ms,
                    thread_id=thread_id,
                    subagent_task_completions=0,
                    hit_subagent_cap=False,
                    hit_tool_budget=False,
                    hit_identical_repeat=False,
                    context_occupancy_tokens=step_occupancy_tokens,
                    context_percentage_consumed=step_context_pct,
                ),
                messages=messages,
                delegate_final=delegate_final,
                output=output,
                final_assistant_text=partial_final_assistant_text,
                envelope=envelope,
            )
        finally:
            # Drain the step-scoped sinks into the executor-level merge
            # targets: this coroutine is the only writer, so parallel
            # steps can never interleave mid-list.
            if step_proposals:
                self.decompose_proposals.extend(step_proposals)
            if step_clarifications:
                self.coverage_clarifications.extend(step_clarifications)
            if decompose_tokens is not None:
                from soothe.sloop.decompose.runtime import (
                    current_jev_state,
                    reset_decompose_runtime,
                )

                # Persist the step's final finish-vs-split verdict so a retry
                # attempt seeds its JEV state instead of re-running the t=0
                # classifier on an identical tool trajectory.
                if loop_state is not None:
                    jev = current_jev_state()
                    if jev is not None and jev.evaluated and jev.verdict:
                        loop_state.step_jev_verdicts[step.id] = jev.verdict
                reset_decompose_runtime(decompose_tokens)

    async def _collect_stream(
        self,
        stream: AsyncGenerator,
        *,
        budget: _ActStreamBudget | None = None,
        step_id: str | None = None,
        step_description: str = "",
        pre_streamed_message_ids: frozenset[str] | None = None,
        dispatch_attempt: int = 0,
    ) -> AsyncGenerator[_StreamCollectChunk, None]:
        """Stream events for real-time display while accumulating the final result.

        Rewrites tool_call_ids to unified `{step_id}:s:{fragment}`, collects
        AIMessage/ToolMessage objects for token/outcome extraction, and yields
        wire events followed by one finalized summary.

        Args:
            stream: Async iterator from `agent.astream()`.
            budget: Optional Act wave budget (subagent `task` cap).
            step_id: When set, rewrite root-graph tool_call_ids to unified format.
            step_description: Step brief copied onto `task` kwargs when the
                model streams empty delegation args.
            pre_streamed_message_ids: Message ids already on the CoreAgent
                checkpoint before this call (resume path). Root-graph
                AIMessages whose id is in this set have their wire events
                suppressed.
            dispatch_attempt: 0-based retry index for progressive idle-deadline
                backoff in the no-progress watchdog.

        Yields:
            `_StreamCollectChunk` — wire events then one finalized summary.
        """
        from langchain_core.messages import AIMessage, AIMessageChunk

        from soothe.sloop.engine.execute.metadata_generator import (
            generate_outcome_metadata,
        )
        from soothe.sloop.utils.ledger_message_dedup import (
            message_reference_id,
        )
        from soothe.sloop.utils.stream_normalize import (
            iter_messages_for_act_aggregation,
            iter_messages_for_delegate_task_scan,
            iter_namespaced_tool_messages,
        )

        chunks: list[str] = []
        # AI stream deltas are token fragments of one streaming hop, not
        # content blocks: they must concatenate onto the same source's part
        # instead of taking the newline separator below (loop 080c rendered
        # "the L\nLM" when deltas were joined as blocks). Every other fragment
        # — tool output, full message, dict frame — finalizes pending delta
        # parts and starts a new newline-separated part. Sources are stream
        # namespaces (root graph = `()`), so interleaved subgraph streams keep
        # their own parts.
        delta_part_index: dict[tuple[str, ...], int] = {}

        # Exact lines the collector appended from tool results (post-
        # truncation). The fallback-output stripper matches these, never the
        # full ToolMessage contents — truncated payloads must still strip.
        tool_payload_lines: set[str] = set()

        def _append_tool_payload(text: str) -> None:
            _append_block(text)
            for line in text.splitlines():
                if line.strip():
                    tool_payload_lines.add(line.strip())

        def _append_ai_delta(text: str, source_ns: tuple[str, ...]) -> None:
            if not text:
                return
            idx = delta_part_index.get(source_ns)
            if idx is not None:
                chunks[idx] += text
            else:
                chunks.append(text)
                delta_part_index[source_ns] = len(chunks) - 1

        def _append_block(text: str) -> None:
            delta_part_index.clear()
            if text:
                chunks.append(text)

        tool_call_count = 0
        subgraph_tool_call_count = 0
        search_calls_total = 0
        search_calls_shell_fallback = 0
        evidence_reads_total = 0
        latest_todos: list[dict[str, Any]] | None = None
        messages: list[BaseMessage] = []  # Collect messages for token extraction
        delegate_task_final_parts: list[str] = []
        delegate_task_ids_seen: set[str] = set()
        tool_args = ToolCallArgsCollector()
        tool_wire_tracker = ToolCallWireStreamTracker()
        subgraph_task_binder = _SubgraphNamespaceTaskBinder()

        # Collect per-tool outcome metadata (structured, no filesystem cache)
        outcomes: list[ToolOutcome] = []

        no_progress_watchdog_triggered = 0
        # Idle deadline with progressive backoff so retries fail genuine
        # deadlocks faster. Only armed while no tool call is in flight.
        watchdog_seconds = self._idle_deadline(dispatch_attempt)
        last_progress_at = time.perf_counter()

        # Degenerate-repetition circuit breaker: stops the Act stream when
        # recent tool calls form a repeating cycle (N identical calls in a row,
        # or an oscillation between a few distinct calls).
        repeat_history: deque[ToolCallEntry] = deque(
            maxlen=_MAX_REPEAT_CYCLE_PERIOD * DEFAULT_IDENTICAL_TOOL_CALL_THRESHOLD
        )

        # Unanswered tool-call ids: queued by AI messages, removed by their
        # answering ToolMessage. Snapshotted onto the budget when the stream
        # stops mid-turn so the step outcome records which calls were cut.
        pending_tool_call_ids: list[str] = []
        # Ids the model actually declared. An empty args dict is only a real
        # zero-arg call when the id was declared; an undeclared id means the
        # args simply never reached the collector.
        declared_tool_call_ids: set[str] = set()

        def _track_pending_tool_calls(msg: BaseMessage) -> None:
            """Queue AI tool-call ids; remove a ToolMessage's answered id."""
            if isinstance(msg, ToolMessage):
                answered = str(getattr(msg, "tool_call_id", "") or "")
                if answered and answered in pending_tool_call_ids:
                    pending_tool_call_ids.remove(answered)
                return
            calls = list(getattr(msg, "tool_calls", None) or [])
            calls.extend(getattr(msg, "tool_call_chunks", None) or [])
            for call in calls:
                call_id = (
                    str(call.get("id") or "")
                    if isinstance(call, dict)
                    else str(getattr(call, "id", "") or "")
                )
                if not call_id:
                    continue
                declared_tool_call_ids.add(call_id)
                if call_id not in pending_tool_call_ids:
                    pending_tool_call_ids.append(call_id)

        def _snapshot_pending_tool_calls() -> None:
            """Snapshot unanswered ids onto the budget (capped, latest first)."""
            if budget is not None:
                budget.cut_pending_tool_calls = list(pending_tool_call_ids[-16:])

        def _task_cap_hit(msg: ToolMessage) -> bool:
            """Return True if the stream must stop (cap exceeded)."""
            if budget is None:
                return False
            if getattr(msg, "name", "") != "task":
                return False
            budget.subagent_task_completions += 1
            cap = budget.max_subagent_tasks_per_wave
            if cap > 0 and budget.subagent_task_completions >= cap:
                budget.hit_subagent_cap = True
                logger.warning(
                    "Subagent task cap reached (%s of %s); stopping Act stream consumption",
                    budget.subagent_task_completions,
                    cap,
                )
                return True
            return False

        def _record_tool_result(msg: ToolMessage, *, from_subgraph: bool = False) -> bool:
            """Record one tool result (main graph, or subgraph when flagged).

            Subgraph results share outcome metadata, payload-line recording,
            search counters and repeat-signature tracking with main results
            and count toward the per-step budget when configured; they skip
            the subagent task cap and `task` payload/delegate handling (the
            delegate-scan loop owns subgraph task finals).

            Returns:
                True when the Act stream must stop (budget/cap).
            """
            nonlocal tool_call_count
            nonlocal subgraph_tool_call_count
            nonlocal search_calls_total
            nonlocal search_calls_shell_fallback
            nonlocal evidence_reads_total
            nonlocal last_progress_at
            nonlocal latest_todos

            messages.append(msg)
            _track_pending_tool_calls(msg)
            if from_subgraph:
                subgraph_tool_call_count += 1
            else:
                tool_call_count += 1
                interval = self._pce_tool_interval()
                if interval and tool_call_count % interval == 0:
                    self._emit_pce(
                        "tool_milestone",
                        step_id=step_id,
                        tool_count=tool_call_count,
                    )
            tool_call_id = msg.tool_call_id
            tool_name = msg.name or "unknown"

            content = msg.content
            msg_status = getattr(msg, "status", None)

            if not from_subgraph and _task_cap_hit(msg):
                _snapshot_pending_tool_calls()
                return True
            text_out = extract_text_from_message_content(content)
            if text_out and not (from_subgraph and tool_name == "task"):
                tool_output = (
                    self._config.agent.middleware.tool_output
                    if self._config and hasattr(self._config, "agent")
                    else None
                )
                if tool_output is not None:
                    max_tool_output_chars = (
                        int(tool_output.code_exec_max_output_chars)
                        if get_outcome_type(tool_name) == "code_exec"
                        else int(tool_output.tool_output_max_chars)
                    )
                else:
                    max_tool_output_chars = (
                        DEFAULT_CODE_EXEC_MAX_OUTPUT_CHARS
                        if get_outcome_type(tool_name) == "code_exec"
                        else DEFAULT_TOOL_OUTPUT_CHARS
                    )
                if len(text_out) > max_tool_output_chars:
                    truncated = preview(
                        text_out,
                        mode="chars",
                        first=max_tool_output_chars // 2,
                        last=max_tool_output_chars // 2,
                    )
                    _append_tool_payload(truncated)
                else:
                    _append_tool_payload(text_out)

            outcome = ToolOutcome.from_dict(
                generate_outcome_metadata(
                    tool_name,
                    content,
                    tool_call_id,
                    tool_status=msg_status,
                )
            )

            outcomes.append(outcome)

            if outcome.has_error:
                logger.warning(
                    "[Tool#%d] %s returned error: %s",
                    tool_call_count,
                    tool_name,
                    log_preview(str(outcome.error_preview or content)[:100], 80),
                )

            if tool_name == "task" and not from_subgraph and text_out.strip():
                tc_id = tool_call_id or ""
                if not (tc_id and tc_id in delegate_task_ids_seen):
                    if tc_id:
                        delegate_task_ids_seen.add(tc_id)
                    clipped = text_out.strip()
                    if len(clipped) > _DELEGATE_FINAL_PER_TASK_CAP:
                        clipped = clipped[:_DELEGATE_FINAL_PER_TASK_CAP]
                    delegate_task_final_parts.append(clipped)

            logged_args = tool_args.lookup(tool_call_id or "")
            if tool_name in {"grep", "glob"}:
                search_calls_total += 1
            elif tool_name == "read_file":
                evidence_reads_total += 1
            elif tool_name == "run_command":
                command = str(logged_args.get("command") or "").lower()
                if "grep" in command or "rg " in command or command.startswith("rg"):
                    search_calls_total += 1
                    search_calls_shell_fallback += 1

            last_progress_at = time.perf_counter()
            logger.debug(
                "[Tool#%d] %s(%s) args=%s → %s, %dB",
                tool_call_count,
                tool_name,
                tool_call_id,
                format_args_for_log(logged_args),
                outcome.metadata.get("type", "unknown"),
                outcome.metadata.get("size_bytes", 0),
            )
            if tool_name == "write_todos":
                todos_payload = logged_args.get("todos")
                if isinstance(todos_payload, list) and todos_payload:
                    latest_todos = todos_payload
                logger.debug(
                    "[write_todos] step=%s id=%s todo list (%d items):\n  %s",
                    step_id or "?",
                    tool_call_id,
                    len(logged_args.get("todos") or [])
                    if isinstance(logged_args.get("todos"), list)
                    else 0,
                    format_todos_for_log(logged_args.get("todos")),
                )

            # Charge per result so the cap holds across continuation hops and
            # action retries that re-enter this collector with the same budget.
            if budget is not None and (not from_subgraph or self._tool_budget_counts_subgraph()):
                budget.tool_call_count += 1
                if (
                    budget.max_tool_calls_per_step > 0
                    and budget.tool_call_count >= budget.max_tool_calls_per_step
                ):
                    budget.hit_tool_budget = True
                    logger.warning(
                        "Tool budget reached (count=%d, max=%d), stopping Act stream with partial results",
                        budget.tool_call_count,
                        budget.max_tool_calls_per_step,
                    )
                    _snapshot_pending_tool_calls()
                    return True

            if (
                budget is not None
                and tool_name not in _IDENTICAL_REPEAT_EXEMPT
                and (logged_args or tool_call_id in declared_tool_call_ids)
            ):
                repeat_history.append(
                    (tool_name, _stable_tool_args_key(logged_args), dict(logged_args))
                )
                period = detect_repeat_cycle(
                    repeat_history, threshold=DEFAULT_IDENTICAL_TOOL_CALL_THRESHOLD
                )
                if period:
                    budget.hit_identical_repeat = True
                    logger.warning(
                        "Tool-call repeat breaker tripped: %s repeated in a "
                        "%d-call cycle %d time(s) (step=%s, tool#%d), stopping Act stream",
                        tool_name,
                        period,
                        DEFAULT_IDENTICAL_TOOL_CALL_THRESHOLD,
                        step_id or "?",
                        tool_call_count,
                    )
                    _snapshot_pending_tool_calls()
                    return True
            return False

        async for chunk in stream:
            now = time.perf_counter()
            # A dispatched tool that has not answered yet is legitimate
            # in-flight work, not a stall: heartbeat sentinels keep the loop
            # turning but never advance `last_progress_at`.
            if (
                watchdog_seconds > 0
                and not pending_tool_call_ids
                and (now - last_progress_at) >= watchdog_seconds
            ):
                no_progress_watchdog_triggered += 1
                await self._maybe_aclose_act_stream(stream, reason="no_progress_watchdog")
                raise DispatchTimeoutError(
                    timeout_seconds=watchdog_seconds,
                    step_id=step_id,
                )
            stream_ns: tuple[str, ...] = ()
            execute_ns_tool_stop = False
            # ToolMessage objects the tuple path already aggregated (by
            # identity, per chunk): the subgraph loop must skip them or the
            # same result is counted twice (once as main, once as subgraph).
            tuple_aggregated_tool_msgs: set[int] = set()

            # Handle tuple format (namespace, mode, data) - canonical format
            if isinstance(chunk, tuple) and len(chunk) == _TUPLE_LEN:
                _ns_chunk, mode_chunk, data_chunk = chunk
                stream_ns = _ns_chunk if _ns_chunk else ()
                emit_chunk = chunk
                tool_update_events: list[dict[str, Any]] = []
                # Suppress wire events for the pre-interrupt AIMessage re-emitted
                # on resume (same id) so the tool call isn't rendered twice.
                suppress_wire = False
                if (
                    step_id
                    and mode_chunk == "messages"
                    and isinstance(data_chunk, (list, tuple))
                    and len(data_chunk) >= 2
                ):
                    stamped_meta = stamped_step_metadata(data_chunk[1], step_id)
                    emit_chunk = (_ns_chunk, mode_chunk, (data_chunk[0], stamped_meta))
                    msg0 = data_chunk[0]
                    task_idx: int | None = None
                    if _ns_chunk and not is_step_level_execute_namespace_key(_ns_chunk):
                        task_idx = subgraph_task_binder.task_idx_for_namespace(stream_ns)
                    if isinstance(msg0, (AIMessage, AIMessageChunk)):
                        filled_msg = _backfill_args(msg0)
                        if not _ns_chunk:
                            subgraph_task_binder.note_main_graph_task_invocations(
                                filled_msg,
                                step_id or "",
                            )
                        rewritten_msg = _rewrite_tool_call_ids_to_unified(
                            filled_msg, step_id, task_idx=task_idx
                        )
                        tool_args.record_ai_pair(
                            filled_msg,
                            rewritten_msg,
                            step_id=step_id,
                            task_idx=task_idx,
                        )
                        enriched_msg = _enrich_task_kwargs(
                            rewritten_msg,
                            step_description=step_description,
                            task_idx=task_idx,
                        )
                        wire_msg = _stringify_chunk_args(enriched_msg)
                        if wire_msg is not msg0:
                            emit_chunk = (_ns_chunk, mode_chunk, (wire_msg, stamped_meta))
                        tool_update_events = enrich_wire_updates_with_collector(
                            wire_updates_from_ai_message(enriched_msg),
                            tool_args,
                        )
                        if not self._emit_complete_stream_tool_updates():
                            # Daemon batch re-carries complete args; partial
                            # frames are never redundant.
                            tool_update_events = filter_redundant_stream_tool_updates(
                                tool_update_events
                            )
                        # Live args while the JSON is still streaming.
                        tool_update_events.extend(
                            tool_wire_tracker.partial_updates_from_message(enriched_msg)
                        )
                        # Suppress wire events for the re-emitted pre-interrupt
                        # root-graph AIMessage on a clarification resume.  Only
                        # root-graph messages (no namespace) match the checkpoint
                        # ids — subgraph messages belong to a different thread.
                        if (
                            pre_streamed_message_ids
                            and not _ns_chunk
                            and message_reference_id(filled_msg) in pre_streamed_message_ids
                        ):
                            suppress_wire = True
                        if _ns_chunk and isinstance(msg0, (AIMessage, AIMessageChunk)):
                            messages.append(rewritten_msg)
                            _track_pending_tool_calls(rewritten_msg)
                            t = extract_text_from_message_content(rewritten_msg.content)
                            if t:
                                _append_ai_delta(t, tuple(str(x) for x in _ns_chunk))
                                last_progress_at = time.perf_counter()
                    elif isinstance(msg0, ToolMessage):
                        modified_msg, tool_update_events = tool_args.promote_tool_message(
                            msg0,
                            step_id=step_id,
                            task_idx=task_idx,
                        )
                        if modified_msg is not msg0:
                            emit_chunk = (_ns_chunk, mode_chunk, (modified_msg, stamped_meta))
                        if _ns_chunk and is_step_level_execute_namespace_key(_ns_chunk):
                            execute_ns_tool_stop = _record_tool_result(modified_msg)
                            tuple_aggregated_tool_msgs.add(id(modified_msg))
                if not suppress_wire:
                    yield _StreamCollectChunk.wire_event(emit_chunk)
                    for tool_ev in tool_update_events:
                        yield _StreamCollectChunk.wire_event((_ns_chunk, "custom", tool_ev))
                chunk = emit_chunk

            stop_act_stream = execute_ns_tool_stop
            if not stop_act_stream:
                for msg in iter_messages_for_act_aggregation(chunk):
                    if isinstance(msg, ToolMessage):
                        if _record_tool_result(msg):
                            stop_act_stream = True
                            break
                    elif isinstance(msg, AIMessageChunk):
                        _track_pending_tool_calls(msg)
                        if not step_id:
                            task_idx = (
                                subgraph_task_binder.task_idx_for_namespace(stream_ns)
                                if stream_ns
                                else None
                            )
                            # For subgraph AIMessageChunks without step_id context, args will be
                            # captured via ToolMessage processing (promote_tool_message) which
                            # ingests from invocation registry and maps provider IDs to unified IDs.
                            tool_args.record_ai_pair(
                                msg,
                                msg,
                                step_id="",
                                task_idx=task_idx,
                            )
                        messages.append(msg)  # Collect chunks for assistant text extraction
                        t = extract_text_from_message_content(msg.content)
                        if t:
                            _append_ai_delta(t, stream_ns)
                            last_progress_at = time.perf_counter()
                    elif isinstance(msg, AIMessage):
                        _track_pending_tool_calls(msg)
                        if not step_id:
                            task_idx = (
                                subgraph_task_binder.task_idx_for_namespace(stream_ns)
                                if stream_ns
                                else None
                            )
                            tool_args.record_ai_pair(
                                msg,
                                msg,
                                step_id="",
                                task_idx=task_idx,
                            )
                        messages.append(msg)
                        t = extract_text_from_message_content(msg.content)
                        if t:
                            _append_ai_delta(t, stream_ns)
                            last_progress_at = time.perf_counter()
                            logger.debug("[AI Message] %s", log_preview(t, chars=150))

            subgraph_tool_updates: list[tuple[tuple[str, ...], dict[str, Any]]] = []
            for ns_tuple, tm in iter_namespaced_tool_messages(chunk):
                # Already aggregated (main-graph count) by the tuple path.
                if id(tm) in tuple_aggregated_tool_msgs:
                    continue
                body_preview = log_preview(
                    extract_text_from_message_content(getattr(tm, "content", "")),
                    chars=160,
                )
                raw_tcid = str(getattr(tm, "tool_call_id", "") or "").strip()
                tname = str(getattr(tm, "name", "") or "unknown").strip() or "unknown"
                # Rewrite provider ID to unified ID for args lookup.
                # Namespaced ToolMessages may have provider IDs; subgraph_placeholder_update
                # requires unified IDs. Ingest from invocation registry and map to unified ID.
                subgraph_task_idx: int | None = None
                if ns_tuple and not is_step_level_execute_namespace_key(ns_tuple):
                    subgraph_task_idx = subgraph_task_binder.task_idx_for_namespace(ns_tuple)
                tool_args.ingest_invocation_registry(raw_tcid)
                rewritten_tm = _rewrite_tool_message_tool_call_id(
                    tm, step_id or "", task_idx=subgraph_task_idx
                )
                unified_tcid = str(getattr(rewritten_tm, "tool_call_id", "") or "").strip()
                # Copy args from provider ID to unified ID (like promote_tool_message does)
                if raw_tcid and unified_tcid and raw_tcid != unified_tcid:
                    raw_args = tool_args.lookup(raw_tcid)
                    if raw_args:
                        tool_args.by_id[unified_tcid] = dict(raw_args)
                is_execute_ns = is_step_level_execute_namespace_key(ns_tuple)
                logger.debug(
                    "[%s] ns=%s name=%s id=%s -> unified=%s preview=%s",
                    "ExecuteTool" if is_execute_ns else "SubagentTool",
                    "/".join(ns_tuple) if ns_tuple else "()",
                    tname,
                    raw_tcid,
                    unified_tcid,
                    body_preview,
                )
                if tname == "write_todos" and not is_execute_ns:
                    wargs = tool_args.lookup(unified_tcid)
                    todos_payload = wargs.get("todos") if wargs else None
                    logger.debug(
                        "[write_todos] step=%s ns=%s id=%s todo list (%d items):\n  %s",
                        step_id or "?",
                        "/".join(ns_tuple) if ns_tuple else "()",
                        unified_tcid,
                        len(todos_payload) if isinstance(todos_payload, list) else 0,
                        format_todos_for_log(todos_payload),
                    )
                # Unified aggregation: subgraph results share outcome, payload,
                # progress and breaker tracking with main results, count toward
                # the budget when configured, and skip subagent task cap and
                # `task` payload/delegate handling.
                if _record_tool_result(rewritten_tm, from_subgraph=True):
                    stop_act_stream = True
                # Step-level execute tools get wire updates from the AIMessage/ToolMessage
                # tuple path above; placeholder updates here are for `tools:` subgraphs only.
                if unified_tcid and tname != "task" and not is_execute_ns:
                    tool_ev = tool_args.subgraph_placeholder_update(unified_tcid, tname)
                    if tool_ev is not None:
                        subgraph_tool_updates.append((ns_tuple, tool_ev))
            for ns_tuple, tool_ev in subgraph_tool_updates:
                yield _StreamCollectChunk.wire_event((ns_tuple, "custom", tool_ev))

            for task_msg in iter_messages_for_delegate_task_scan(chunk):
                text_out = extract_text_from_message_content(task_msg.content)
                if not text_out.strip():
                    continue
                tc_id = getattr(task_msg, "tool_call_id", "") or ""
                if tc_id and tc_id in delegate_task_ids_seen:
                    continue
                if tc_id:
                    delegate_task_ids_seen.add(tc_id)
                clipped = text_out.strip()
                if len(clipped) > _DELEGATE_FINAL_PER_TASK_CAP:
                    clipped = clipped[:_DELEGATE_FINAL_PER_TASK_CAP]
                delegate_task_final_parts.append(clipped)

            if stop_act_stream:
                await self._maybe_aclose_act_stream(stream, reason="act_budget_cap")
                break

            if isinstance(chunk, dict) and "model" not in chunk:
                if "content" in chunk:
                    _append_block(str(chunk["content"]))
                    last_progress_at = time.perf_counter()
                elif "output" in chunk:
                    _append_block(str(chunk["output"]))
                    last_progress_at = time.perf_counter()
                elif "text" in chunk:
                    _append_block(str(chunk["text"]))
                    last_progress_at = time.perf_counter()
            elif hasattr(chunk, "content") and not isinstance(chunk, (tuple, dict)):
                _append_block(str(chunk.content))
                last_progress_at = time.perf_counter()

        delegate_final_text = ""
        if delegate_task_final_parts:
            delegate_final_text = "\n\n".join(delegate_task_final_parts)
            if len(delegate_final_text) > DELEGATE_FINAL_WAVE_CAP:
                delegate_final_text = delegate_final_text[:DELEGATE_FINAL_WAVE_CAP]

        has_tool_error = any(o.has_error for o in outcomes)
        reuse_metrics = get_tool_reuse_metrics_snapshot()
        execution_metrics = {
            "search_calls_total": int(search_calls_total),
            "search_calls_shell_fallback": int(search_calls_shell_fallback),
            "evidence_reads_total": int(evidence_reads_total),
            "no_progress_watchdog_triggered": int(no_progress_watchdog_triggered),
            **{k: int(v) for k, v in reuse_metrics.items()},
        }
        yield _StreamCollectChunk.finalized(
            output=join_text_fragments(chunks),
            main_tool_count=tool_call_count,
            messages=messages,
            delegate_final=delegate_final_text,
            outcomes=outcomes,
            has_error=has_tool_error,
            subgraph_tool_count=subgraph_tool_call_count,
            execution_metrics=execution_metrics,
            latest_todos=latest_todos,
            tool_payload_lines=frozenset(tool_payload_lines),
        )
