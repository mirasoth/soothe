"""Textual UI adapter: stream daemon events into Textual widgets."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from time import monotonic
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from typing import Protocol

    from langchain_core.runnables import RunnableConfig

    class _SeedLoopTokenFromCheckpointCallback(Protocol):
        def __call__(self, total: int, *, approximate: bool = False) -> None: ...

    class _RefreshTokenDisplaysCallback(Protocol):
        def __call__(self, *, approximate: bool = False) -> None: ...

    class _TurnTokensCallback(Protocol):
        def __call__(
            self,
            input_tokens: int,
            output_tokens: int,
            *,
            approximate: bool = False,
        ) -> None: ...

    class _LoopTokenTotalCallback(Protocol):
        def __call__(self) -> int: ...

    class _LoopTokenBreakdownCallback(Protocol):
        def __call__(self) -> tuple[int, int, int]: ...

    class _AuthoritativeLoopTokensCallback(Protocol):
        def __call__(
            self,
            _goal_run_tokens: int,
            *,
            source: str = "backend",
            token_source: str = "",
        ) -> None: ...


from langchain_core.messages import AIMessage, HumanMessage
from soothe_client.appkit.turn import run_turn_pipeline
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
from soothe_client.core.subagent_wire import (
    is_allowlisted_subagent_event_type,
)
from soothe_client.display.message_processing import (
    extract_tool_args_dict,
    ingest_tool_call_stream_state,
    tool_ids_touched_by_stream_message,
)
from soothe_client.display.tool_result import extract_tool_result_payload
from soothe_client.ux.execute_namespace import STEP_ID_METADATA_KEY
from soothe_client.ux.loop_stream import (
    LOOP_ASSISTANT_OUTPUT_PHASES,
    assistant_output_phase,
    is_goal_completion_stream_terminal,
    is_stream_terminal,
)
from soothe_client.ux.stream_tool_wire import STREAM_TOOL_CALL_UPDATE, TOOL_CALL_UPDATES_BATCH
from soothe_client.ux.task_namespace import (
    TaskScope,
    is_inner_subgraph_task_tool_id,
    parse_unified_tool_call_id,
    row_key_for_subgraph_tool,
    task_scope_step_id,
    task_scope_task_idx,
)
from soothe_client.wire.codec import (
    messages_from_wire_dicts,
)

from soothe_cli._cli_context import CLIContext
from soothe_cli.commands.subagent_routing import parse_subagent_from_input
from soothe_cli.display.spinner_labels import (
    SPINNER_LABEL_EXECUTING,
    SPINNER_LABEL_INPUT,
    SPINNER_LABEL_OFFLOADING,
    SPINNER_LABEL_RETRYING,
    SPINNER_LABEL_SUBMITTING,
    SPINNER_LABEL_SYNTHESIZING,
    SPINNER_LABEL_THINKING,
    SPINNER_LABEL_TOOLS,
    SPINNER_LABEL_WRITING,
    map_plan_phase_spinner_label,
)
from soothe_cli.runtime.parse.tool_call_resolution import (
    build_streaming_args_overlay,
    is_step_card_tool_scope,
    materialize_ai_blocks_with_resolved_tools,
    merge_tool_display_args,
    predict_main_execute_tool_call_id,
    resolve_stream_tool_name,
    resolve_tool_result_row_key,
    should_ingest_tool_for_step_stats,
    tool_args_meaningful,
)
from soothe_cli.runtime.presentation.duration_format import format_duration
from soothe_cli.runtime.presentation.engine import PresentationEngine
from soothe_cli.runtime.presentation.renderer_base import RendererBase
from soothe_cli.runtime.presentation.subagent_task_display import (
    format_subagent_task_assistant_for_display,
)
from soothe_cli.runtime.state.file_tracker import (
    FILE_CHANGE_TOOLS,
    FileOpTracker,
    track_file_operation,
)
from soothe_cli.runtime.state.session_stats import (
    ModelStats,
    SessionStats,
    SpinnerStatus,
    TurnEventStats,
    TurnLatencyStats,
    build_goal_completed_log_event,
    build_turn_finished_log_event,
    format_cli_log_event,
    format_token_count,
)
from soothe_cli.runtime.state.step_router import StepTaskRouter
from soothe_cli.runtime.token_events_debug import TokenEventTrace
from soothe_cli.runtime.token_usage import (
    extract_stream_message_token_usage,
    fetch_conversation_token_count,
)
from soothe_cli.runtime.turn.prepare import (
    STEP_DISPATCH_RETRY_EVENT,
    STEP_HEARTBEAT_EVENT,
    PreparedTurnChunk,
    TurnPrepareState,
    prepare_turn_chunk,
)
from soothe_cli.runtime.wire.messages import normalize_lc_stream_message
from soothe_cli.settings import build_stream_config
from soothe_cli.tui.composer_mode import parse_mode_prefix_from_input
from soothe_cli.tui.file_change_notify import (
    complete_file_change_preview,
    handle_file_change_result_without_active_track,
    mount_file_change_preview,
)
from soothe_cli.tui.input import MediaTracker, parse_file_mentions
from soothe_cli.tui.widgets.messages import (
    REPORT_VARIANT,
    AppMessage,
    AssistantMessage,
    CognitionGoalTreeMessage,
    CognitionReasonMessage,
    CognitionStepMessage,
    StructuredAskUserWidget,
    SummarizationMessage,
    create_subagent_card,
    flush_deferred_tools_refreshes,
    reset_turn_tool_refresh_state,
)
from soothe_cli.tui.widgets.messages.cognition_goal_tree import (
    _normalize_step_dependencies,
    collect_running_step_stats,
)
from soothe_cli.tui.widgets.messages.mode_followup_bar import ModeFollowUpBar
from soothe_cli.ux.subagent_wire_display import (
    SubagentWireRenderKind,
    classify_subagent_wire_render,
    subagent_wire_row_params,
)

logger = logging.getLogger(__name__)

STREAM_CANCELLED_MESSAGE = "Cancelled by user"

# LLM call boundary — separates reasoning from different LLM calls
LLM_CALL_BOUNDARY = "soothe.cognition.llm.call.boundary"
# Plan-phase cognition card (not yet in soothe_client.core.events exports used by CLI).
STRANGE_LOOP_REASONED = "soothe.cognition.strange_loop.reasoned"

# Single-chunk loop assistant phases mount immediately (avoid "Writing..." spinner).
_INSTANT_LOOP_ASSISTANT_PHASES = frozenset({"chitchat", "plan_direct", "autonomous_goal"})


def _retain_assistant_ns_on_stream_terminal(
    message: Any,
    *,
    ns_key: tuple[Any, ...],
    assistant_message_by_namespace: dict[tuple[Any, ...], Any],
    is_main_agent: bool,
) -> bool:
    """Return True when `stream_terminal` must not release the namespace card.

    Loop-tagged assistant streams append deltas onto one `AssistantMessage`.
    """
    if is_main_agent and ns_key in assistant_message_by_namespace:
        return True
    phase = assistant_output_phase(message)
    return phase is not None and phase in LOOP_ASSISTANT_OUTPUT_PHASES


class TextualUIAdapter:
    """Adapter for rendering agent output to Textual widgets.

    This adapter provides an abstraction layer between the agent execution and the
    Textual UI, allowing streaming output to be rendered as widgets.
    """

    def __init__(
        self,
        mount_message: Callable[..., Awaitable[None]],
        update_status: Callable[[str], None],
        set_spinner: Callable[..., Awaitable[None]] | None = None,
        pause_spinner: Callable[[str], Awaitable[None]] | None = None,
        resume_spinner: Callable[[], Awaitable[None]] | None = None,
        set_active_message: Callable[[str | None], None] | None = None,
        sync_message_content: Callable[[str, str], None] | None = None,
    ) -> None:
        """Initialize the adapter."""
        self._mount_message = mount_message
        """Async callback to mount a message widget to the chat."""

        self._update_status = update_status
        """Callback to update the status bar text."""

        self._set_spinner = set_spinner
        """Callback to show/hide loading spinner."""

        self._pause_spinner = pause_spinner
        """Callback to pause the thinking-row spinner (clarification wait)."""

        self._resume_spinner = resume_spinner
        """Callback to resume the thinking-row spinner after clarification."""

        self._set_active_message = set_active_message
        """Callback to set the active streaming message ID (pass `None` to clear)."""

        self._sync_message_content = sync_message_content
        """Callback to sync final message content back to the store after streaming."""

        self._apply_card_wire_frame: Callable[[Any], Awaitable[bool]] | None = None
        """Optional App callback to apply daemon ``soothe.card.*`` custom frames (live SoT)."""

        # State tracking
        self._tool_display_by_call_id: dict[str, CognitionStepMessage] = {}
        """Stable tool_call_id → step card for subagent activity and pending-tool routing."""

        self._current_step_messages: dict[str, CognitionStepMessage] = {}
        """Map of StrangeLoop act step IDs to step card widgets."""

        self._step_by_namespace: dict[tuple[Any, ...], CognitionStepMessage] = {}
        """Active step card per stream namespace (main-agent tool aggregation)."""

        self._last_completed_main_step_execute_prose: str = ""
        """Execute-phase prose frozen when the main-namespace step completes.

        Used to suppress a duplicate standalone ``goal_completion`` assistant card when
        the runner replays the same body for headless (``ledger_direct``); the TUI
        already shows that text on the step card.
        """

        self.interaction_mode: str | None = None
        """Current interaction mode (``"plan"`` / ``"ask"`` / ``None``=agent) for step card titles."""

        self._last_main_flushed_assistant_prose: str = ""
        """Body last written to a main-namespace ``AssistantMessage`` via flush.

        After ``chunk_position == last`` the adapter pops ``assistant_message_by_namespace``,
        so ``goal_completion`` cannot use ``existing_msg`` to detect an already-mounted
        execute card; this field preserves the final text for dedupe (``execute_wave`` path).
        """

        self._goal_completion_mounted_this_turn: bool = False
        """True when a standalone ``goal_completion`` assistant card was mounted this turn."""

        self._pending_follow_on: dict[str, Any] | None = None
        """Parked user-confirmed goal handoff (unified follow-on) awaiting the
        operator's confirm/dismiss on the client follow-up bar. Set from the
        ``completed`` event (``follow_on.confirmation == "user"``) or from the
        resume history fetch; consumed by confirm/dismiss."""

        self._tool_to_step: dict[str, CognitionStepMessage] = {}
        """tool_call_id → step card while awaiting a matching ``ToolMessage``."""

        self._step_router = StepTaskRouter()
        """Per-turn routing for parallel steps, root tools, and subagent namespaces."""

        self._file_change_previews_shown: set[str] = set()
        """tool_call_ids that already have a non-blocking file-change preview card."""

        self._file_change_widgets: dict[str, Any] = {}
        """tool_call_id → mounted preview widget (finalized in place on tool completion)."""

        self._file_preview_assistant_id: str | None = None
        """Agent id for the active turn (path resolution in file previews)."""

        # Intake-only orphan SubAgent cards by invocation_id (no in-step SubAgent cards).
        self._orphan_cards_by_invocation: dict[str, Any] = {}
        """``invocation_id`` → orphan SubAgent card (no parent step task row)."""

        # Token display callbacks (set by the app after construction)
        self._seed_loop_token_from_checkpoint: _SeedLoopTokenFromCheckpointCallback | None = None
        """Seed accumulated loop usage from checkpoint or conversation estimate."""

        self._on_turn_tokens: _TurnTokensCallback | None = None
        """Called with per-turn input/output deltas to accumulate loop usage."""

        self._get_loop_token_total: _LoopTokenTotalCallback | None = None
        """Return the current accumulated loop token total for persistence."""

        self._get_loop_token_breakdown: _LoopTokenBreakdownCallback | None = None
        """Return ``(baseline, goal_run, display_total)`` for debug tracing."""

        self._on_refresh_token_displays: _RefreshTokenDisplaysCallback | None = None
        """Refresh loop token usage on the thinking row or status bar."""

        self._on_begin_loop_turn_tokens: Callable[[], None] | None = None
        """Reset per-turn goal counters at the start of each daemon turn."""

        self._apply_authoritative_loop_tokens: _AuthoritativeLoopTokensCallback | None = None
        """Merge backend ``total_tokens_used`` from StrangeLoop lifecycle events."""

        self._token_event_trace = TokenEventTrace()
        """Per-turn debug counters for token lifecycle events (DEBUG log)."""

        self._clarification_pending: bool = False
        """RFC-622: True while the loop graph is paused on ``await_clarification``.

        Set when ``soothe.loop.clarification.requested`` arrives and survives the
        end of the current turn so the next ``send_turn`` can attach
        ``clarification_answer=True`` and the input UI can hint that text will
        be routed as the answer instead of a new goal. Cleared on
        ``soothe.loop.clarification.answered`` or after a clarification answer
        turn is dispatched.
        """

        self._plan_approve_follow_on_pending: bool = False
        """True while a plan-approve follow-on exec goal is in flight.

        Set when ``STRANGE_LOOP_COMPLETED`` arrives carrying ``follow_on``
        (plan approved). The daemon enqueues a fresh exec goal after the
        plan-mode goal terminates. Kept True through the stream gap so the
        thinking row keeps showing "Submitting" instead of going blank during
        the re-attach round-trip. Cleared when the exec goal's
        ``STRANGE_LOOP_STARTED`` arrives, or when the re-attach gives up.
        """

        self._execute_wave_total: int = 0
        """Steps in the current execute batch (for thinking-row progress)."""

        self._execute_wave_completed: int = 0
        """Completed steps in the current execute batch."""

        self._clarification_input_by_step: dict[str, StructuredAskUserWidget] = {}
        """Active ``StructuredAskUserWidget`` widgets keyed by step id.

        Entry is added when a clarification request arrives and removed once
        the user submits the dialog (the app handler renders the answers on
        the step card and forwards them to the daemon). Cards render inside
        ``_approval_dock`` when bound; tests/fallbacks without a dock use the
        legacy inline transcript mount.
        """

        self._approval_dock: Any | None = None
        """``ApprovalDockBar`` reference (IG-CLNT-005), bound by the app.

        Pending clarification/approval cards are pushed here instead of the
        ``#messages`` transcript so they stay pinned above the queued-goals
        bar and are never flushed by new messages. ``None`` keeps the legacy
        inline mount (unit-test harnesses)."""

        self._clarification_answers_pending: list[str] | None = None
        """RFC-622: per-question answers paired with the next clarification turn.

        Set by the app's clarification submit handler so ``execute_task_textual``
        can forward them on the wire as ``clarification_answers``. Cleared once
        attached to ``send_turn`` so a subsequent normal turn does not reuse
        stale answers.
        """

        self._last_plan_execution_mode: str | None = None
        """Execution mode from the latest ``plan_decision`` (``dependency`` / ``parallel``).

        Used for step-card lifecycle (stuck predecessor finalization); the plan
        panel header shows ``task_complexity`` instead.
        """

        self._plan_step_order: list[str] = []
        """Step ids from the latest plan wave in planner list order."""

        self._plan_step_ids: set[str] = set()
        """Step ids declared in the latest plan wave."""

        self._plan_step_dependencies: dict[str, tuple[str, ...]] = {}
        """Normalized dependency lists keyed by in-wave step id."""

        self._goal_tree_message: CognitionGoalTreeMessage | None = None
        """In-memory goal→steps state for the Ctrl+t plan quick view (not mounted in #messages)."""

    def _sync_goal_tree_live_stats(self) -> None:
        """Snapshot live step counters before a terminal footer freezes the plan."""
        tree = self._goal_tree_message
        if tree is None:
            return
        try:
            tree.sync_running_live_stats(collect_running_step_stats(self._current_step_messages))
        except Exception:  # noqa: BLE001
            logger.debug("failed to snapshot live goal tree stats", exc_info=True)

    def finalize_pending_tools_with_error(
        self,
        error: str,
        *,
        interrupt_goal_tree: bool = True,
    ) -> None:
        """Mark all pending/running tool widgets as error and clear tracking.

        This is used as a safety net when an unexpected exception aborts
        streaming before matching `ToolMessage` results are received.

        Args:
        error: Error text to display in each pending tool widget.
        interrupt_goal_tree: When False, clear tool tracking without
        overwriting a terminal plan-panel footer (stream-end after a
        successful goal completion).
        """
        tree = self._goal_tree_message
        self._sync_goal_tree_live_stats()
        for tcid, step_w in list(self._tool_to_step.items()):
            step_w.set_tool_error(tcid, error, duration_ms=0)
        _clear_adapter_step_tool_registry(self, clear_step_messages=False)
        _finalize_orphan_subagent_cards(self, success=False, summary=error)
        self._orphan_cards_by_invocation.clear()
        self._last_completed_main_step_execute_prose = ""
        self._last_main_flushed_assistant_prose = ""
        self._file_change_previews_shown.clear()
        self._file_change_widgets.clear()
        self._file_preview_assistant_id = None
        if interrupt_goal_tree and tree is not None:
            tree.set_interrupted(error)

        # Clear active streaming message to avoid stale "active" state in the store.
        if self._set_active_message:
            self._set_active_message(None)

    def finalize_pending_steps_with_error(
        self,
        message: str,
        *,
        only_in_flight: bool = False,
        interrupt_goal_tree: bool = True,
    ) -> None:
        """Mark in-flight step cards as interrupted and clear tracking.

        Args:
        message: Error text shown on interrupted step cards / plan footer.
        only_in_flight: When True, only interrupt cards still `running`;
        completed cards are dropped from the registry without UX change.
        interrupt_goal_tree: When False, skip plan-panel `set_interrupted`
        (preserves a success footer after goal completion).
        """
        tree = self._goal_tree_message
        self._sync_goal_tree_live_stats()
        display_message = (
            tree.interrupted_status_label(message)
            if tree is not None and interrupt_goal_tree
            else message
        )
        targets = {
            sid: step_msg
            for sid, step_msg in self._current_step_messages.items()
            if (not only_in_flight) or _step_card_is_in_flight(step_msg)
        }
        for step_id in targets:
            _finalize_task_rows_for_step(
                self,
                step_id,
                success=False,
            )
        if targets or not only_in_flight:
            _finalize_orphan_subagent_cards(self, success=False, summary=message)
        for step_msg in targets.values():
            step_msg.set_interrupted(display_message)
        _clear_adapter_step_tool_registry(self)
        self._orphan_cards_by_invocation.clear()
        self._last_completed_main_step_execute_prose = ""
        self._last_main_flushed_assistant_prose = ""
        if interrupt_goal_tree and self._goal_tree_message is not None:
            self._goal_tree_message.set_interrupted(message)

    def clear_live_session_ui(self) -> None:
        """Drop in-memory plan/step/clarification state for /clear or loop switch.

        The Ctrl+t plan panel reads `_goal_tree_message` (not mounted in
        `#messages`), so transcript clears must also null this handle or the
        panel keeps showing the previous loop's plan. Clarification flags are
        cleared so the next turn on a new loop is not treated as an answer.
        """
        self._goal_tree_message = None
        _clear_adapter_step_tool_registry(self)
        self._orphan_cards_by_invocation.clear()
        self._file_change_previews_shown.clear()
        self._file_change_widgets.clear()
        self._file_preview_assistant_id = None
        self._last_completed_main_step_execute_prose = ""
        self._last_main_flushed_assistant_prose = ""
        self._goal_completion_mounted_this_turn = False
        self._clarification_pending = False
        self._clarification_answers_pending = None
        self._plan_approve_follow_on_pending = False
        self._pending_follow_on = None
        self._clarification_input_by_step.clear()
        dock = getattr(self, "_approval_dock", None)
        if dock is not None:
            dock.clear_pending()
        self._execute_wave_total = 0
        self._execute_wave_completed = 0
        self._last_plan_execution_mode = None
        self._plan_step_order.clear()
        self._plan_step_ids.clear()
        self._plan_step_dependencies.clear()
        if self._set_active_message:
            self._set_active_message(None)


def _step_card_is_in_flight(widget: Any) -> bool:  # noqa: ANN401
    """True when a step card is still executing (not success/error/awaiting)."""
    return getattr(widget, "_status", "") == "running"


def _clear_adapter_step_tool_registry(
    adapter: TextualUIAdapter,
    *,
    clear_step_messages: bool = True,
) -> None:
    """Drop live step/tool routing maps (stream-end and finalize cleanup)."""
    if clear_step_messages:
        adapter._current_step_messages.clear()
    adapter._tool_to_step.clear()
    adapter._step_by_namespace.clear()
    adapter._tool_display_by_call_id.clear()
    adapter._step_router.reset_turn()


def _stream_end_pending_error_message(
    adapter: TextualUIAdapter,
    daemon_session: Any,  # noqa: ANN401  # TuiDaemonSession
) -> str:
    """Choose a user-visible label when the stream ends with in-flight steps."""
    from soothe_cli.cli.execution.daemon_errors import (
        is_daemon_worker_subprocess_lost,
        is_daemon_worker_thread_lost,
    )

    if bool(getattr(daemon_session, "last_turn_cancellation_seen", False)):
        return STREAM_CANCELLED_MESSAGE
    end_state = getattr(daemon_session, "last_turn_end_state", None)
    if end_state == "stopped":
        return STREAM_CANCELLED_MESSAGE
    if end_state == "connection_lost":
        return "Connection lost during stream"
    err_msg = getattr(daemon_session, "last_turn_error_message", None) or ""
    if is_daemon_worker_thread_lost(err_msg) or is_daemon_worker_subprocess_lost(err_msg):
        return "Worker stopped during stream"
    if end_state == "idle" and any(
        _step_card_is_in_flight(widget) for widget in adapter._current_step_messages.values()
    ):
        return "Stream ended before steps completed"
    return "Stream ended unexpectedly"


# ---------------------------------------------------------------------------
# Turn UI coalescing
# ---------------------------------------------------------------------------

_TOOL_UI_COALESCE_SEC = 0.05
_EXECUTE_WAVE_UI_COALESCE_SEC = 0.2
_CHUNK_YIELD_INTERVAL = 12
_CHUNK_YIELD_BUDGET_SEC = 0.016

# Hard cap on how long an attach-only read (``skip_daemon_send_turn``) waits
# for the first progress event before giving up. A stale ``live`` probe can
# leave the TUI attached to a phantom follow-on turn whose runner already
# exited; without this bound the thinking row spins for minutes until the
# daemon's 5-minute status reconciliation catches up. ``TimeoutError`` raised
# here is caught by the normal agent-execution error path, which falls back to
# ``_process_next_from_queue``.
_ATTACH_ONLY_IDLE_TIMEOUT_S = 45.0


class TurnToolUiCoalescer:
    """Batch tool-card repaints, dedupe wire kwargs, and yield during dense streams."""

    def __init__(self) -> None:
        reset_turn_tool_refresh_state()
        self._chunk_count = 0
        self._burst_start = monotonic()
        self._last_flush_at = 0.0
        self._wire_args_fingerprint: dict[str, str] = {}
        self.execute_wave_active = False

    def reset_turn(self) -> None:
        """Clear per-turn state (new user turn)."""
        reset_turn_tool_refresh_state()
        self._chunk_count = 0
        self._burst_start = monotonic()
        self._last_flush_at = 0.0
        self._wire_args_fingerprint.clear()
        self.execute_wave_active = False

    def note_wire_apply(self, tool_call_id: str, args: dict[str, Any]) -> bool:
        """Record a wire kwargs payload.

        Returns:
        True when the same `(tool_call_id, args)` was already applied.
        """
        key = str(tool_call_id).strip()
        if not key:
            return False
        try:
            fp = json.dumps(args, sort_keys=True, default=str)
        except (TypeError, ValueError):
            fp = repr(args)
        if self._wire_args_fingerprint.get(key) == fp:
            return True
        self._wire_args_fingerprint[key] = fp
        return False

    def wire_applied(self, tool_call_id: str) -> bool:
        """True when wire has already delivered displayable kwargs for this id."""
        return str(tool_call_id).strip() in self._wire_args_fingerprint

    def should_skip_messages_arg_refresh(self, tool_call_id: str) -> bool:
        """Skip messages-path arg refresh when execute wave uses wire authority."""
        if not self.execute_wave_active:
            return False
        return self.wire_applied(tool_call_id)

    def _coalesce_interval_sec(self) -> float:
        if self.execute_wave_active:
            return _EXECUTE_WAVE_UI_COALESCE_SEC
        return _TOOL_UI_COALESCE_SEC

    async def after_chunk(self, *, force_flush: bool = False) -> None:
        """Yield to Textual when needed and flush deferred tool-list repaints."""
        self._chunk_count += 1
        now = monotonic()
        if self._chunk_count % _CHUNK_YIELD_INTERVAL == 0:
            await asyncio.sleep(0)
            self._burst_start = now
        elif now - self._burst_start >= _CHUNK_YIELD_BUDGET_SEC:
            await asyncio.sleep(0)
            self._burst_start = now

        if force_flush or (now - self._last_flush_at) >= self._coalesce_interval_sec():
            flush_deferred_tools_refreshes(force=force_flush)
            self._last_flush_at = now

    async def flush_final(self) -> None:
        """Force pending tool UI updates at end of turn or interrupt."""
        flush_deferred_tools_refreshes(force=True)


__all__ = [
    "TurnToolUiCoalescer",
]

# ---------------------------------------------------------------------------
# Stream formatting
# ---------------------------------------------------------------------------


def _is_summarization_chunk(metadata: dict | None) -> bool:
    """Return True when metadata marks a summarization middleware chunk."""
    if metadata is None:
        return False
    return metadata.get("lc_source") == "summarization"


def print_usage_table(
    stats: SessionStats,
    wall_time: float,
    console: Any,
) -> None:
    """Print a model-usage stats table to a Rich console."""
    from rich.table import Table

    has_time = wall_time >= 0.1  # noqa: PLR2004
    if not (stats.request_count or stats.input_tokens or has_time):
        return

    if stats.per_model:
        multi_model = len(stats.per_model) > 1
        show_cache = bool(stats.cache_read_tokens or stats.cache_creation_tokens)
        table = Table(
            show_header=True,
            header_style="bold",
            box=None,
            padding=(0, 2, 0, 0),
            show_edge=False,
        )
        table.add_column("Model", style="dim")
        table.add_column("Reqs", justify="right", style="dim")
        table.add_column("InputTok", justify="right", style="dim")
        table.add_column("OutputTok", justify="right", style="dim")
        table.add_column("TotalTok", justify="right", style="dim")
        if show_cache:
            table.add_column("Cache(rd/wr)", justify="right", style="dim")

        def _row(label: str, ms: ModelStats) -> list[str]:
            cells = [
                label,
                str(ms.request_count),
                format_token_count(ms.input_tokens),
                format_token_count(ms.output_tokens),
                format_token_count(ms.total_tokens),
            ]
            if show_cache:
                cells.append(
                    f"{format_token_count(ms.cache_read_tokens)}/"
                    f"{format_token_count(ms.cache_creation_tokens)}"
                )
            return cells

        if multi_model:
            for model_name, ms in stats.per_model.items():
                table.add_row(*_row(model_name, ms))
            table.add_row(
                *_row(
                    "Total",
                    ModelStats(
                        request_count=stats.request_count,
                        input_tokens=stats.input_tokens,
                        output_tokens=stats.output_tokens,
                        total_tokens=stats.total_tokens,
                        cache_read_tokens=stats.cache_read_tokens,
                        cache_creation_tokens=stats.cache_creation_tokens,
                    ),
                )
            )
        else:
            model_label = next(iter(stats.per_model))
            table.add_row(
                *_row(
                    model_label,
                    ModelStats(
                        request_count=stats.request_count,
                        input_tokens=stats.input_tokens,
                        output_tokens=stats.output_tokens,
                        total_tokens=stats.total_tokens,
                        cache_read_tokens=stats.cache_read_tokens,
                        cache_creation_tokens=stats.cache_creation_tokens,
                    ),
                )
            )

        console.print()
        console.print("[bold]Usage Stats[/bold]")
        console.print(table)
    if has_time:
        console.print()
        console.print(
            f"Agent active  {format_duration(wall_time)}",
            style="dim",
            highlight=False,
        )


def canonical_subgraph_tool_ids(
    ns_key: tuple[str, ...],
    raw_tool_call_id: str,
    *,
    task_scope: TaskScope | None,
) -> tuple[str, str]:
    """Return `(merge_lookup_id, row_key)` for a subgraph tool invocation."""
    raw = str(raw_tool_call_id).strip()
    if not raw:
        return "", ""
    row_key = row_key_for_subgraph_tool(ns_key, raw, task_scope=task_scope)
    _, type_code, _, _ = parse_unified_tool_call_id(row_key)
    if type_code == "t":
        return row_key, row_key
    return raw, row_key


def alias_subgraph_pending_and_overlay(
    pending_tool_calls_lc: dict[str, dict[str, Any]],
    streaming_overlay: dict[str, dict[str, Any]],
    router: Any,
    ns_key: tuple[str, ...],
) -> None:
    """Mirror provider tool-call ids under unified task-level ids when scope is bound."""
    ts = router.resolve_task_scope(ns_key)
    if ts is None:
        return
    for oid, pend in list(pending_tool_calls_lc.items()):
        if not isinstance(pend, dict):
            continue
        merge_id, _row = canonical_subgraph_tool_ids(ns_key, oid, task_scope=ts)
        if not merge_id or merge_id == oid:
            continue
        if merge_id not in pending_tool_calls_lc:
            pending_tool_calls_lc[merge_id] = dict(pend)
        oargs = streaming_overlay.get(oid)
        if isinstance(oargs, dict) and oargs:
            prev = streaming_overlay.get(merge_id)
            if isinstance(prev, dict) and prev:
                merged = dict(prev)
                merged.update(oargs)
                streaming_overlay[merge_id] = merged
            else:
                streaming_overlay[merge_id] = dict(oargs)


def _log_step_completion_stats(
    log: logging.Logger,
    step_id: str,
    widget: Any,
    success: bool,
    duration_ms: int,
    tool_call_count: int,
) -> None:
    """Compact step-completion trace (DEBUG only)."""
    rows = getattr(widget, "_rows", []) or []
    task_rows = sum(1 for r in rows if getattr(r, "is_task_row", False))
    log.debug(
        "[Step] %s done success=%s duration_ms=%d tools=%d rows=%d task=%d",
        step_id,
        success,
        duration_ms,
        tool_call_count,
        len(rows),
        task_rows,
    )


def _is_orphan_subagent_card(card: Any) -> bool:
    """True when `card` is an intake-only orphan SubAgent widget."""
    check = getattr(card, "_is_orphan_subagent_card", None)
    if callable(check):
        return bool(check())
    return bool(str(getattr(card, "_subagent_type", "") or "").strip())


def _finalize_orphan_subagent_cards(
    adapter: TextualUIAdapter,
    *,
    success: bool,
    summary: str,
) -> None:
    """Complete and unregister all orphan SubAgent cards."""
    for inv, card in list(adapter._orphan_cards_by_invocation.items()):
        _complete_subagent_card(
            card,
            success=success,
            duration_ms=0,
            summary=summary,
        )
        adapter._orphan_cards_by_invocation.pop(inv, None)


async def _mount_orphan_subagent_card(
    adapter: TextualUIAdapter,
    *,
    subagent: str,
    invocation_id: str,
    step_id: str,
    description: str,
) -> Any | None:
    """Create and mount an orphan SubAgent card for intake-only wired invoke."""
    inv = str(invocation_id or "").strip()
    name = str(subagent or "").strip() or "subagent"
    if not inv:
        return None
    existing = adapter._orphan_cards_by_invocation.get(inv)
    if existing is not None:
        return existing
    sid = str(step_id or "").strip() or f"WIRE-{inv[:6]}"
    desc = str(description or "").strip() or f"{name} task"
    card = create_subagent_card(
        step_id=sid,
        description=desc,
        subagent_type=name,
        task_idx=0,
        id=f"orphan-{uuid.uuid4().hex[:8]}",
    )
    card._invocation_id = inv
    adapter._orphan_cards_by_invocation[inv] = card
    await _mount_subagent_card_if_needed(adapter, card)
    # Tools may have been buffered on root ns before this card was mounted.
    _route_pending_main_tools_to_orphans(adapter, adapter._step_router)
    return card


def _complete_orphan_subagent_card(
    adapter: TextualUIAdapter,
    *,
    invocation_id: str,
    success: bool,
    duration_ms: int,
    summary: str,
) -> None:
    inv = str(invocation_id or "").strip()
    if not inv:
        return
    card = adapter._orphan_cards_by_invocation.get(inv)
    if card is None:
        return
    _complete_subagent_card(
        card,
        success=success,
        duration_ms=duration_ms,
        summary=summary,
    )
    adapter._orphan_cards_by_invocation.pop(inv, None)


def _route_orphan_wire_event(
    adapter: TextualUIAdapter,
    *,
    event_type: str,
    data: dict[str, Any],
) -> bool:
    """Route `soothe.subagent.*` events onto an orphan card via `invocation_id`."""
    inv = str(data.get("invocation_id") or "").strip()
    if not inv:
        return False
    card = adapter._orphan_cards_by_invocation.get(inv)
    if card is None:
        return False
    step_id = str(getattr(card, "_step_id", "") or data.get("step_id") or "").strip()
    subagent = str(getattr(card, "_subagent_type", "") or "").strip()
    task_tcid = f"{step_id}:s:task:0" if step_id else f"wire:{inv}:task:0"
    task_scope: TaskScope = (task_tcid, subagent, step_id)
    return _route_subagent_wire_event(
        adapter,
        event_type=event_type,
        data=data,
        task_scope=task_scope,
    )


def _lookup_orphan_card_by_step_id(
    adapter: TextualUIAdapter,
    step_id: str,
) -> Any | None:
    """Return an orphan wired card that shares the trivial-plan display step_id."""
    sid = str(step_id or "").strip()
    if not sid:
        return None
    # Unified tool ids parse to hyphen form (``HYE-01``); host/orphan cards may
    # still carry underscore wire form (``HYE_01``). Compare both.
    sid_norm = sid.replace("_", "-")
    for orphan in adapter._orphan_cards_by_invocation.values():
        orphan_sid = str(getattr(orphan, "_step_id", "") or "").strip()
        if orphan_sid == sid or orphan_sid.replace("_", "-") == sid_norm:
            return orphan
    return None


def _first_active_orphan_card(adapter: TextualUIAdapter) -> Any | None:
    """Return any active intake-only orphan SubAgent card (insertion order)."""
    for orphan in adapter._orphan_cards_by_invocation.values():
        if orphan is not None:
            return orphan
    return None


def _orphan_card_for_tool_call(
    adapter: TextualUIAdapter,
    *,
    tool_call_id: str,
    step_id: str = "",
) -> Any | None:
    """Resolve an orphan card for a stamped intake-only tool call id."""
    parsed_sid, _, _, _ = parse_unified_tool_call_id(str(tool_call_id or "").strip())
    for sid in (parsed_sid, str(step_id or "").strip()):
        if sid:
            orphan = _lookup_orphan_card_by_step_id(adapter, sid)
            if orphan is not None:
                return orphan
    return None


def _route_pending_main_tools_to_orphans(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
) -> int:
    """Flush root-ns buffered tools onto orphan SubAgent cards when step ids match."""
    pending = router.take_pending_main_tools_matching(
        lambda item: _orphan_card_for_tool_call(adapter, tool_call_id=item.tool_call_id) is not None
    )
    routed = 0
    for item in pending:
        orphan = _orphan_card_for_tool_call(adapter, tool_call_id=item.tool_call_id)
        if orphan is None:
            router.buffer_main_tool(
                item.tool_call_id,
                item.name,
                item.args,
                raw_args=item.raw_args,
            )
            continue
        _ingest_tool_on_display_card(
            adapter,
            orphan,
            display_key=item.tool_call_id,
            tool_name=item.name,
            args=item.args,
            raw_args=item.raw_args,
        )
        routed += 1
    return routed


def _register_execute_namespace_binding(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    ns_key: tuple[str, ...],
    *,
    step_id: str = "",
) -> None:
    """Bind an execute namespace to its step card for later lookups.

    Custom loop events (step_started, step_completed) carry the root namespace
    `()` and register the step card under `_step_by_namespace[()]`. But LLM
    message chunks — including `usage_metadata` for token accounting — arrive
    under the actual execute namespace (e.g. `("execute:{thread_id}",)` or a
    parallel branch `("execute:{thread_id}", "N")`). Without binding, the
    namespace lookup in `_resolve_token_target_card` misses for parallel
    waves where the single-active-step fallback cannot disambiguate.

    Called when a step-scope tool call or message is first seen for an execute
    namespace so subsequent token-usage chunks resolve correctly.
    """
    if not ns_key or not is_step_card_tool_scope(ns_key=ns_key):
        return
    if adapter._step_by_namespace.get(ns_key) is not None:
        return  # already bound
    sid = str(step_id or "").strip()
    if sid:
        step_w = adapter._current_step_messages.get(sid)
        if step_w is not None:
            adapter._step_by_namespace[ns_key] = step_w
            return
    # Single active step: infer the binding
    if len(router.active_step_ids) == 1:
        only_sid = next(iter(router.active_step_ids))
        step_w = adapter._current_step_messages.get(only_sid)
        if step_w is not None:
            adapter._step_by_namespace[ns_key] = step_w


_STEP_REASONING_EXCLUDED_PHASES: frozenset[str] = frozenset({"execute_step", "execute_wave"})
"""Loop phases whose assistant text already has a dedicated display path."""


def _is_step_reasoning_candidate(
    *,
    is_step_scope: bool,
    text: str,
    reasoning_text: str,
    message: Any,
    phase_loop: Any,
) -> bool:
    """True when assistant text belongs on the step card's Reasoning branch.

    Covers the CoreAgent (deepagents) reply emitted after a tool call: it
    arrives without a loop ``phase``, so it matches no user-visible output
    phase and would otherwise be dropped. Excludes text already owned by
    another path — loop-tagged user output (``goal_completion``, ``chitchat``,
    intent hints, …) and captured thinking tokens (``reasoning_text``).
    """
    return (
        is_step_scope
        and bool(text.strip())
        and not reasoning_text
        and assistant_output_phase(message) is None
        and phase_loop not in _STEP_REASONING_EXCLUDED_PHASES
    )


def _step_card_from_message_metadata(
    adapter: TextualUIAdapter,
    metadata: Any,
) -> Any | None:
    """Resolve the step card stamped on a ``messages`` chunk's metadata.

    Parallel waves re-emit every step's LLM chunks under the root namespace
    ``()`` (each step is a direct top-level CoreAgent stream), so
    namespace-based routing cannot attribute them. The executor stamps the
    owning step id onto the metadata pair element; resolve through it first.
    Deliberately does not cache into ``_step_by_namespace`` — the root key is
    shared by every step in the wave.
    """
    if not isinstance(metadata, dict):
        return None
    sid = str(metadata.get(STEP_ID_METADATA_KEY) or "").strip()
    if not sid:
        return None
    _, widget = _lookup_step_card(adapter, sid)
    return widget


def _resolve_step_card_for_scoped_text(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    ns_key: tuple[str, ...],
    message: Any = None,
    metadata: Any = None,
) -> Any | None:
    """Resolve the step card that owns untagged assistant text (step reasoning).

    Step-scoped assistant text — the CoreAgent (deepagents) reply emitted after
    a tool call — arrives without a loop ``phase``, so it cannot be attributed
    through the phase-based paths. Resolution mirrors token accounting: the
    step id stamped on message metadata (parallel-wave attribution) first,
    then the bound namespace, then step id inferred from ``tool_calls``, then
    the single active step. When the metadata key is absent and the fallback
    resolves a card the namespace is bound so later chunks of the same message
    hit the direct lookup; stamped resolutions never bind because the root
    namespace is shared across wave steps.

    Returns ``None`` when no unambiguous step card exists (intake chatter,
    parallel waves without a binding or stamp) so callers keep their current
    behavior.
    """
    if not is_step_card_tool_scope(ns_key=ns_key):
        return None
    stamped = _step_card_from_message_metadata(adapter, metadata)
    if stamped is not None:
        return stamped
    step_w = adapter._step_by_namespace.get(ns_key)
    if step_w is None:
        step_w = _resolve_token_target_card(adapter, router, ns_key, message=message)
    if step_w is None and len(router.active_step_ids) == 1:
        only_sid = next(iter(router.active_step_ids))
        step_w = adapter._current_step_messages.get(only_sid)
    if step_w is not None and adapter._step_by_namespace.get(ns_key) is None:
        adapter._step_by_namespace[ns_key] = step_w
    return step_w


def _apply_backend_loop_tokens_event(
    adapter: TextualUIAdapter,
    data: dict[str, Any],
    *,
    source: str,
    step_id: str = "",
) -> None:
    """Trace and merge backend `total_tokens_used` from a lifecycle event."""
    has_total_field = "total_tokens_used" in data
    total_used = int(data.get("total_tokens_used") or 0) if has_total_field else None
    if source == "plan_phase":
        label = str(data.get("label", "")).strip()
        adapter._token_event_trace.note_plan_phase(
            label=label,
            total_tokens_used=total_used,
            has_total_field=has_total_field,
        )
    elif source == "completed":
        adapter._token_event_trace.note_completed(
            total_tokens_used=total_used,
            has_total_field=has_total_field,
        )
    else:
        adapter._token_event_trace.note_step_completed(
            step_id=step_id,
            total_tokens_used=total_used,
            has_total_field=has_total_field,
        )
    if adapter._apply_authoritative_loop_tokens is not None and has_total_field:
        adapter._apply_authoritative_loop_tokens(
            int(total_used or 0),
            source=source,
            token_source=str(data.get("token_usage_source") or ""),
        )


def _resolve_token_target_card(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    ns_key: tuple[str, ...],
    *,
    message: Any = None,
) -> Any | None:
    """Resolve step or orphan SubAgent card for per-card token accounting.

    Main execute and in-step task namespaces update the parent step card.
    Intake-only orphan SubAgent cards keep their own token totals.
    """
    if is_step_card_tool_scope(ns_key=ns_key):
        step_w = adapter._step_by_namespace.get(ns_key)
        if step_w is not None:
            return step_w
        # Try to infer step_id from tool_calls on the message (parallel waves)
        if message is not None:
            tool_calls = getattr(message, "tool_calls", None) or []
            for tc in tool_calls:
                # Tool calls can be dicts (LangChain) or objects
                tcid = ""
                if isinstance(tc, dict):
                    tcid = str(tc.get("id", "") or "").strip()
                else:
                    tcid = str(getattr(tc, "id", "") or "").strip()
                if tcid:
                    parsed_sid, _, _, _ = parse_unified_tool_call_id(tcid)
                    if parsed_sid:
                        step_w = adapter._current_step_messages.get(parsed_sid)
                        if step_w is not None:
                            adapter._step_by_namespace[ns_key] = step_w
                            return step_w
        if len(router.active_step_ids) == 1:
            only_sid = next(iter(router.active_step_ids))
            return adapter._current_step_messages.get(only_sid)
        return None
    task_scope = router.resolve_task_scope(ns_key)
    if task_scope is None:
        return None
    step_id = task_scope_step_id(task_scope)
    orphan = _lookup_orphan_card_by_step_id(adapter, step_id)
    if orphan is not None:
        return orphan
    return adapter._current_step_messages.get(step_id)


def _ingest_tool_on_display_card(
    adapter: TextualUIAdapter,
    card: Any,
    *,
    display_key: str,
    tool_name: str,
    args: dict[str, Any],
    raw_args: str = "",
) -> None:
    """Register or update one tool row on a step or orphan SubAgent card."""
    row_id = str(display_key).strip()
    resolved_args = dict(args or {})
    if raw_args and not extract_tool_args_dict(resolved_args):
        parsed = extract_tool_args_dict({"_raw": raw_args})
        if parsed:
            resolved_args = parsed
    if card.has_tool_call_row(row_id):
        card.update_tool_args(row_id, resolved_args)
    else:
        card.add_tool_call(row_id, tool_name, resolved_args, raw_args=raw_args)
    adapter._tool_to_step[row_id] = card


async def _mount_subagent_card_if_needed(
    adapter: TextualUIAdapter,
    subagent_card: Any | None,
) -> None:
    """Mount a newly created orphan SubAgent card when not already on the list."""
    if subagent_card is None or getattr(subagent_card, "is_mounted", False):
        return
    mount_result = adapter._mount_message(subagent_card)
    if mount_result is not None:
        await mount_result


def _complete_subagent_card(
    subagent_card: Any,
    *,
    success: bool,
    duration_ms: int,
    summary: str,
) -> None:
    """Finalize one orphan SubAgent card."""
    if getattr(subagent_card, "_status", "") in ("success", "error"):
        return
    start = getattr(subagent_card, "_start_time", None)
    dur = duration_ms
    if dur <= 0 and start is not None:
        dur = int((time.time() - start) * 1000)
    build_index = getattr(subagent_card, "_build_row_index", None)
    tool_count = int(build_index().total_tool_count) if callable(build_index) else 0
    subagent_card.set_complete(success, dur, tool_count, summary)


def _finalize_task_rows_for_step(
    adapter: TextualUIAdapter,
    step_id: str,
    *,
    success: bool,
) -> None:
    """Mark open task-delegation rows complete when the parent step finishes."""
    sid = str(step_id or "").strip()
    if not sid:
        return
    step_w = adapter._current_step_messages.get(sid)
    if step_w is None:
        return
    terminal = "success" if success else "error"
    changed = False
    for row in getattr(step_w, "_rows", []) or []:
        if not getattr(row, "is_task_row", False):
            continue
        phase = (getattr(row, "phase", "") or "pending").strip().lower()
        if phase in ("pending", "running", "skipped"):
            row.phase = terminal
            row.started_at = None
            changed = True
    if changed:
        sync = getattr(step_w, "_sync_step_card_surface", None)
        if callable(sync):
            sync()


def _display_target_for_task_scope(
    adapter: TextualUIAdapter,
    task_scope: TaskScope,
) -> Any | None:
    """Resolve orphan SubAgent card or parent step card for a task scope.

    In-step `task` delegations no longer create SubAgent cards — activity and
    tool counts live on the parent step card. Intake-only orphans remain.
    """
    step_id = task_scope_step_id(task_scope)
    orphan = _lookup_orphan_card_by_step_id(adapter, step_id)
    if orphan is not None:
        return orphan
    if not step_id:
        return None
    return adapter._current_step_messages.get(step_id)


def _wire_step_row_id(step_id: str, task_idx: int, tool_name: str, seq: int) -> str:
    """Unified subgraph id for a synthetic subagent progress row."""
    wire_frag = str(step_id).strip().replace("-", "_")
    slug = str(tool_name or "step").strip().lower().replace(" ", "_") or "step"
    return f"{wire_frag}:t{task_idx}:{slug}:{seq}"


def _ingest_wire_step_on_display_card(
    card: Any,
    *,
    step_id: str,
    task_idx: int,
    tool_name: str,
    args: dict[str, Any],
    phase: str,
    duration_ms: int,
) -> None:
    """Register one curated wire step as a tool-like row on step/orphan card."""
    seq = int(getattr(card, "_wire_step_seq", 0) or 0)
    card._wire_step_seq = seq + 1  # type: ignore[attr-defined]
    row_id = _wire_step_row_id(step_id, task_idx, tool_name, seq)
    if card.has_tool_call_row(row_id):
        card.update_tool_args(row_id, dict(args or {}))
    else:
        card.add_tool_call(row_id, tool_name, dict(args or {}))
    if phase == "running":
        card.set_tool_running(row_id)
    elif phase in ("error", "failed", "rejected"):
        card.set_tool_error(row_id, "Failed", duration_ms=duration_ms)
    else:
        card.set_tool_success(row_id, "", duration_ms=duration_ms)


def _apply_subagent_wire_step_event(
    adapter: TextualUIAdapter,
    *,
    event_type: str,
    data: dict[str, Any],
    task_scope: TaskScope,
) -> bool:
    """Render row-style subagent wire events on orphan or parent step card."""
    params = subagent_wire_row_params(event_type, data)
    if params is None:
        return False
    tool_name, args, phase, duration_ms = params
    step_id = task_scope_step_id(task_scope)
    if not step_id:
        return True
    task_idx = task_scope_task_idx(task_scope, step_id)
    card = _display_target_for_task_scope(adapter, task_scope)
    if card is None:
        return True
    _ingest_wire_step_on_display_card(
        card,
        step_id=step_id,
        task_idx=task_idx,
        tool_name=tool_name,
        args=args,
        phase=phase,
        duration_ms=duration_ms,
    )
    return True


def _apply_subagent_wire_activity_event(
    adapter: TextualUIAdapter,
    *,
    event_type: str,
    data: dict[str, Any],
    task_scope: TaskScope,
) -> bool:
    """Render note-style subagent wire events on orphan or parent step card.

    Planner `*.progress` on orphan cards is swallowed (no activity notes; stage
    is not shown on the title). Other subagent progress still appends activity lines.
    """
    et = str(event_type or "").strip()
    step_id = task_scope_step_id(task_scope)
    if not step_id:
        return True
    card = _display_target_for_task_scope(adapter, task_scope)
    if card is None:
        return True

    # Planner progress on orphan cards is swallowed: no activity notes, no stage
    # title. Other subagent progress still appends activity lines.
    if et == "soothe.subagent.planner.progress" and _is_orphan_subagent_card(card):
        return True

    from soothe_cli.ux.subagent_progress import summarize_subagent_wire_activity

    line = summarize_subagent_wire_activity(et, data).strip()
    if not line:
        return False
    task_tcid = str(task_scope[0] or "").strip()
    append = getattr(card, "append_subagent_activity", None)
    if not callable(append):
        return True
    if _is_orphan_subagent_card(card):
        append(line)
    else:
        append(line, task_tool_call_id=task_tcid)
    return True


def _apply_subagent_wire_lifecycle_event(
    adapter: TextualUIAdapter,
    *,
    event_type: str,
    data: dict[str, Any],
    task_scope: TaskScope,
) -> bool:
    """Handle subagent `*.completed` / `*.failed` wire events."""
    et = str(event_type or "").strip()
    if not (et.endswith(".completed") or et.endswith(".failed")):
        return False
    step_id = task_scope_step_id(task_scope)
    if et.endswith(".failed"):
        success = False
        summary = str(data.get("failure_reason") or data.get("error") or "Failed").strip()
    else:
        if "success" in data and data.get("success") is not None:
            success = bool(data.get("success"))
        else:
            success = True
        summary = str(data.get("summary") or data.get("failure_reason") or "Done").strip()
    if not summary:
        summary = "Done" if success else "Failed"
    duration_ms = int(data.get("duration_ms", 0) or 0)

    # Intake-only orphans only — in-step task markers sync on the parent step card.
    inv = str(data.get("invocation_id") or "").strip()
    card = adapter._orphan_cards_by_invocation.get(inv) if inv else None
    if card is None:
        card = _lookup_orphan_card_by_step_id(adapter, step_id)
        if card is not None:
            inv = str(getattr(card, "_invocation_id", "") or "").strip() or inv

    if card is not None:
        _complete_subagent_card(
            card,
            success=success,
            duration_ms=duration_ms,
            summary=summary,
        )
        if inv:
            adapter._orphan_cards_by_invocation.pop(inv, None)
        return True

    # In-step task delegation: sync the task marker on the parent step card.
    step_w = adapter._current_step_messages.get(step_id) if step_id else None
    if step_w is None:
        return True
    task_key = str(task_scope[0] or "").strip()
    sync_fn = getattr(step_w, "_sync_task_row_status_from_subagent", None)
    if callable(sync_fn) and task_key:
        sync_fn(task_key, success)
    return True


def _route_subagent_wire_event(
    adapter: TextualUIAdapter,
    *,
    event_type: str,
    data: dict[str, Any],
    task_scope: TaskScope,
) -> bool:
    """Route a curated subagent wire event to the unified display protocol handlers."""
    kind = classify_subagent_wire_render(event_type)
    if kind is SubagentWireRenderKind.ACTIVITY_ROW:
        return _apply_subagent_wire_step_event(
            adapter,
            event_type=event_type,
            data=data,
            task_scope=task_scope,
        )
    if kind is SubagentWireRenderKind.ACTIVITY_NOTE:
        return _apply_subagent_wire_activity_event(
            adapter,
            event_type=event_type,
            data=data,
            task_scope=task_scope,
        )
    if kind is SubagentWireRenderKind.LIFECYCLE_END:
        return _apply_subagent_wire_lifecycle_event(
            adapter,
            event_type=event_type,
            data=data,
            task_scope=task_scope,
        )
    return False


def _route_subgraph_tool_call(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    *,
    ns_key: tuple[str, ...],
    lookup_id: str,
    display_key: str,
    tool_name: str,
    args: dict[str, Any],
    raw_args: str = "",
) -> bool:
    """Route a subgraph tool to its orphan card (if any) or parent step card."""
    display = str(display_key or lookup_id).strip()
    parsed_sid, _, _, _ = parse_unified_tool_call_id(display or str(lookup_id))
    orphan = _lookup_orphan_card_by_step_id(adapter, parsed_sid) if parsed_sid else None
    if orphan is not None:
        _ingest_tool_on_display_card(
            adapter,
            orphan,
            display_key=display,
            tool_name=tool_name,
            args=args,
            raw_args=raw_args,
        )
        router.discard_pending_subgraph_tool(ns_key, str(lookup_id).strip())
        return True
    routed = router.try_route_subgraph_tool(
        ns_key=ns_key,
        lookup_id=str(lookup_id).strip(),
        display_key=display,
        tool_name=tool_name,
        args=args,
        raw_args=raw_args,
        step_cards=adapter._current_step_messages,
        tool_to_step=adapter._tool_to_step,
        tool_display_by_call_id=adapter._tool_display_by_call_id,
    )
    if routed:
        return True
    return _fallback_ingest_subgraph_tool_on_step_card(
        adapter,
        router,
        lookup_id=str(lookup_id),
        display_key=display,
        tool_name=tool_name,
        args=args,
        raw_args=raw_args,
        ns_key=ns_key,
    )


def _route_pending_subgraph_tools(adapter: TextualUIAdapter, router: StepTaskRouter) -> int:
    """Flush buffered subgraph tools onto orphan or parent step cards."""
    pending = router.pending_subgraph_tools()
    routed = 0
    for item in pending:
        if _route_subgraph_tool_call(
            adapter,
            router,
            ns_key=item.ns_key,
            lookup_id=item.lookup_id,
            display_key=item.display_key,
            tool_name=item.tool_name,
            args=item.args,
            raw_args=item.raw_args,
        ):
            routed += 1
    return routed


def _ingest_main_task_tool_on_step_card(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    tool_call_id: str,
    display_args: dict[str, Any],
    *,
    bound_step_id: str,
) -> None:
    """Register a main-graph `task` delegation on the step card (no SubAgent card)."""
    tcid = str(tool_call_id).strip()
    sid = str(bound_step_id).strip()
    if not tcid or is_inner_subgraph_task_tool_id(tcid):
        return
    raw_st = display_args.get("subagent_type", "")
    subagent_type = raw_st.strip() if isinstance(raw_st, str) else ""
    if subagent_type:
        router.register_task_spawn(tcid, subagent_type, step_id=sid)
    if not sid:
        _route_pending_subgraph_tools(adapter, router)
        return
    norm_tcid = router.normalize_task_delegation_id(
        step_id=sid,
        tool_call_id=tcid,
    )
    step_w = _resolve_step_widget_for_tool(
        adapter,
        router,
        bound_step_id=sid,
        ns_key=(),
    )
    if step_w is not None:
        _register_main_tool_on_step_card(
            adapter,
            router,
            step_w,
            norm_tcid,
            "task",
            display_args,
            is_task_row=True,
        )
        adapter._tool_display_by_call_id[norm_tcid] = step_w

    _route_pending_subgraph_tools(adapter, router)


def _register_main_tool_on_step_card(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    step_w: CognitionStepMessage,
    tool_call_id: str,
    tool_name: str,
    args: dict[str, Any],
    *,
    raw_args: str = "",
    is_task_row: bool = False,
) -> None:
    """Register a main-graph tool row and promote the step card when authorized.

    Task delegations add a flat marker on the step card only — no SubAgent card.
    """
    tcid = str(tool_call_id).strip()
    if is_task_row and tool_name == "task":
        existing_type = args.get("subagent_type")
        if not existing_type or not str(existing_type).strip():
            spawn_scope = router._spawns_by_task_id.get(tcid)
            if spawn_scope is not None and len(spawn_scope) >= 2:
                args["subagent_type"] = str(spawn_scope[1] or "").strip()
    if step_w.has_tool_call_row(tcid):
        step_w.update_tool_args(tcid, args)
    else:
        step_w.add_tool_call(
            tcid,
            tool_name,
            args,
            raw_args=raw_args,
            is_task_row=is_task_row,
        )
    router.maybe_promote_step_to_running(
        step_w,
        tcid,
        step_cards=adapter._current_step_messages,
    )
    adapter._tool_to_step[tcid] = step_w


def _resolve_step_widget_for_tool(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    *,
    bound_step_id: str,
    ns_key: tuple[str, ...],
) -> CognitionStepMessage | None:
    """Resolve the step card that should own main-namespace tool stats."""
    sid = str(bound_step_id or "").strip()
    if sid:
        step_w = adapter._current_step_messages.get(sid)
        if step_w is not None:
            return step_w
    step_w = adapter._step_by_namespace.get(ns_key)
    if step_w is not None:
        return step_w
    if len(router.active_step_ids) == 1 and not sid:
        only_sid = next(iter(router.active_step_ids))
        return adapter._current_step_messages.get(only_sid)
    return None


def _fallback_ingest_subgraph_tool_on_step_card(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    *,
    lookup_id: str,
    display_key: str,
    tool_name: str,
    args: dict[str, Any],
    raw_args: str = "",
    ns_key: tuple[str, ...],
) -> bool:
    """Best-effort fallback when namespace routing cannot resolve a parent task.

    Keeps subgraph tool rows on the step card so running task markers can show
    per-task tool counts (and intake-only orphans still use their own cards).
    """
    lookup = str(lookup_id or "").strip()
    display = str(display_key or "").strip()
    if not lookup:
        return False
    if is_inner_subgraph_task_tool_id(lookup):
        return False
    parsed_sid, type_code, _, _ = parse_unified_tool_call_id(lookup)
    bound_step_id = parsed_sid or router.step_id_for_tool(lookup)
    step_w = _resolve_step_widget_for_tool(
        adapter,
        router,
        bound_step_id=bound_step_id,
        ns_key=ns_key,
    )
    if step_w is None:
        return False
    row_id = lookup if type_code == "t" else (display or lookup)
    resolved_args = dict(args or {})
    # Placeholder args like {"_subgraph_tool": true} are not meaningful.
    # Parse raw_args when resolved_args lacks real invocation kwargs.
    meaningful_args = extract_tool_args_dict(resolved_args)
    if raw_args and not meaningful_args:
        parsed = extract_tool_args_dict({"_raw": raw_args})
        if parsed:
            resolved_args = parsed
    _register_main_tool_on_step_card(
        adapter,
        router,
        step_w,
        row_id,
        tool_name,
        resolved_args,
        raw_args=raw_args,
    )
    adapter._tool_display_by_call_id[row_id] = step_w
    return True


def _sync_goal_tree_step_phase(
    adapter: TextualUIAdapter,
    step_id: str,
    phase: str,
    *,
    description: str = "",
) -> None:
    """Update the live goal tree row for a step lifecycle transition."""
    tree = adapter._goal_tree_message
    if tree is None:
        return
    tree.set_step_phase(step_id, phase, description=description or None)


async def _ensure_goal_tree_message(
    adapter: TextualUIAdapter,
    *,
    goal: str = "",
) -> CognitionGoalTreeMessage:
    """Create or refresh in-memory goal tree state for the plan quick view."""
    tree = adapter._goal_tree_message
    if tree is not None:
        if goal.strip():
            tree._goal_text = goal.strip()
        tree.mark_loop_started()
        return tree
    widget = CognitionGoalTreeMessage(
        goal=goal.strip() or "Goal",
        id=f"goal-tree-{uuid.uuid4().hex[:8]}",
    )
    widget.mark_loop_started()
    adapter._goal_tree_message = widget
    return widget


async def cleanup_stale_plan_step_cards(
    adapter: TextualUIAdapter,
    *,
    steps: list[dict[str, Any]],
) -> None:
    """Drop stale pending step cards after replan; do not mount future steps.

    Planned and queued steps appear only in the Ctrl+T plan quick view (goal tree).
    Step cards mount in the message list when `step_started` fires.
    """
    planned_ids = {
        str(row.get("id", "")).strip()
        for row in steps
        if isinstance(row, dict) and str(row.get("id", "")).strip()
    }
    for sid, widget in list(adapter._current_step_messages.items()):
        if widget._status == "pending" and sid not in planned_ids:
            if widget.is_mounted:
                await widget.remove()
            adapter._current_step_messages.pop(sid, None)
            for ns, bound in list(adapter._step_by_namespace.items()):
                if bound is widget:
                    adapter._step_by_namespace.pop(ns, None)


def _step_card_lookup_keys(step_id: str) -> list[str]:
    """Return dict lookup keys for a step id (canonical and wire variants)."""
    sid = str(step_id or "").strip()
    if not sid:
        return []
    keys = [sid]
    wire = sid.replace("-", "_")
    if wire not in keys:
        keys.append(wire)
    dash = sid.replace("_", "-")
    if dash not in keys:
        keys.append(dash)
    return keys


def _lookup_step_card(
    adapter: TextualUIAdapter,
    step_id: str,
) -> tuple[str, CognitionStepMessage | None]:
    """Resolve a tracked step card by registry key or widget `_step_id`."""
    for key in _step_card_lookup_keys(step_id):
        widget = adapter._current_step_messages.get(key)
        if widget is not None:
            return key, widget
    target = str(step_id or "").strip()
    for key, widget in adapter._current_step_messages.items():
        if str(getattr(widget, "_step_id", "") or "").strip() == target:
            return key, widget
    return "", None


def _pop_step_card_from_adapter(
    adapter: TextualUIAdapter,
    step_id: str,
) -> CognitionStepMessage | None:
    """Remove and return the step card for `step_id`, trying alias keys."""
    dict_key, widget = _lookup_step_card(adapter, step_id)
    if widget is None:
        return None
    adapter._current_step_messages.pop(dict_key, None)
    for key in _step_card_lookup_keys(step_id):
        adapter._current_step_messages.pop(key, None)
    return widget


def _record_plan_step_dag(adapter: TextualUIAdapter, raw_steps: list[Any]) -> None:
    """Capture in-wave step order and dependency edges from `plan_decision`."""
    order: list[str] = []
    dep_map: dict[str, tuple[str, ...]] = {}
    in_plan: set[str] = set()
    for raw in raw_steps:
        if not isinstance(raw, dict):
            continue
        sid = str(raw.get("id", "")).strip()
        if not sid:
            continue
        order.append(sid)
        in_plan.add(sid)
        raw_deps = raw.get("dependencies")
        deps = _normalize_step_dependencies(raw_deps)
        if deps:
            dep_map[sid] = deps
    adapter._plan_step_order = order
    adapter._plan_step_ids = in_plan
    adapter._plan_step_dependencies = dep_map


def _dependency_stuck_predecessor_ids(
    adapter: TextualUIAdapter,
    next_step_id: str,
) -> set[str]:
    """Return in-plan predecessors that may be finalized when `next_step_id` starts."""
    next_id = str(next_step_id or "").strip()
    if not next_id:
        return set()

    in_plan = set(adapter._plan_step_ids)
    if next_id in adapter._plan_step_dependencies:
        declared = adapter._plan_step_dependencies[next_id]
        if declared:
            return {dep for dep in declared if dep in in_plan}

    if adapter._last_plan_execution_mode != "dependency":
        return set()

    order = adapter._plan_step_order
    try:
        idx = order.index(next_id)
    except ValueError:
        return set()
    if idx <= 0:
        return set()
    predecessor = order[idx - 1]
    if predecessor in in_plan:
        return {predecessor}
    return set()


def _finalize_stuck_dependency_predecessors(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    *,
    next_step_id: str,
    ns_key: tuple[Any, ...],
) -> None:
    """Finalize predecessor cards still `running` when a dependent step starts."""
    if adapter._last_plan_execution_mode != "dependency":
        return
    next_id = str(next_step_id or "").strip()
    if not next_id:
        return
    stuck_predecessors = _dependency_stuck_predecessor_ids(adapter, next_id)
    if not stuck_predecessors:
        return
    for sid, widget in list(adapter._current_step_messages.items()):
        card_id = str(getattr(widget, "_step_id", "") or sid).strip()
        if card_id == next_id:
            continue
        if card_id not in stuck_predecessors:
            continue
        if getattr(widget, "_status", "") != "running":
            continue
        logger.warning(
            "Dependency step %s started while %s still running in UI; finalizing predecessor",
            next_id,
            card_id,
        )
        router.on_step_completed(card_id)
        adapter._current_step_messages.pop(sid, None)
        complete_tracked_step_card(
            adapter,
            router,
            step_id=card_id,
            widget=widget,
            ns_key=ns_key,
            success=True,
            duration_ms=0,
            tool_call_count=_step_card_tool_count(widget),
            summary="Done",
        )


# ---------------------------------------------------------------------------
# Stream messages
# ---------------------------------------------------------------------------


def _coerce_ai_message_for_blocks(message: Any) -> Any:
    """Best-effort dict → `AIMessage` / `AIMessageChunk` for block extraction.

    If the wire payload uses `type: \"AIMessage\"` (class name) instead of `ai`,
    :func:`messages_from_dict` would fail; :func:`envelope_langchain_message_dict`
    canonicalizes first (see `daemon_session`).
    """
    from langchain_core.messages import AIMessageChunk

    if isinstance(message, (AIMessage, AIMessageChunk)):
        return message
    if not isinstance(message, dict):
        return message
    try:
        restored = messages_from_wire_dicts([message])
        if restored and isinstance(restored[0], (AIMessage, AIMessageChunk)):
            return restored[0]
    except Exception:
        logger.debug("TUI could not coerce dict to AIMessage for blocks", exc_info=True)
    return message


def _expand_nonstandard_tool_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map LangChain `non_standard` tool wrappers to plain `tool_call` blocks.

    Anthropic-style `tool_use` content is often stored as
    `{\"type\": \"non_standard\", \"value\": {\"type\": \"tool_use\", ...}}`.
    The TUI loop only understands `tool_call` / `tool_call_chunk` — without this,
    tool cards never mount for Claude/Anthropic providers.
    """
    out: list[dict[str, Any]] = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        if b.get("type") != "non_standard":
            out.append(b)
            continue
        val = b.get("value")
        if not isinstance(val, dict):
            out.append(b)
            continue
        inner_t = val.get("type")
        if inner_t == "tool_use":
            out.append(
                {
                    "type": "tool_call",
                    "name": val.get("name"),
                    "id": val.get("id"),
                    "args": val.get("input") if val.get("input") is not None else {},
                }
            )
            continue
        if inner_t in ("tool_call", "tool_call_chunk"):
            out.append(
                {
                    "type": inner_t,
                    "name": val.get("name"),
                    "id": val.get("id"),
                    "args": val.get("args"),
                    "index": val.get("index"),
                }
            )
            continue
        out.append(b)
    return out


def _tui_main_assistant_body_for_dedupe(raw: str) -> str:
    """Normalize assistant text the same way as :func:`_flush_assistant_text_ns` input."""
    return format_subagent_task_assistant_for_display(
        RendererBase.repair_concatenated_output(raw or ""),
    ).strip()


def _tui_goal_completion_matches_prior_main_visible_answer(
    adapter: TextualUIAdapter,
    *,
    ns_key: tuple[Any, ...],
    output_text: str,
    pending_execute_text: str = "",
) -> bool:
    """Return True when `goal_completion` duplicates an already-shown main answer.

    Covers (1) `execute_step` prose on `CognitionStepMessage`, (2) prose last flushed to a
    standalone `AssistantMessage`, and (3) prose still in `pending_text_by_namespace` that
    was already streamed into an `AssistantMessage` via `append_content` but not yet
    flushed (`goal_completion` can arrive before the stream terminal frame or end-of-turn
    flush — common for direct daemon runs; subagent routing often interleaves flushes differently).
    """
    if ns_key != ():
        return False
    body = _tui_main_assistant_body_for_dedupe(output_text)
    if not body:
        return False
    priors = [
        _tui_main_assistant_body_for_dedupe(adapter._last_completed_main_step_execute_prose),
        _tui_main_assistant_body_for_dedupe(adapter._last_main_flushed_assistant_prose),
        _tui_main_assistant_body_for_dedupe(pending_execute_text),
    ]
    priors = [p for p in priors if p]
    if not priors:
        return False
    # Never suppress a full synthesis report when only a shorter preview was shown.
    if len(body) > max(len(p) for p in priors):
        return False
    return any(body == p for p in priors)


def _tui_effective_ai_blocks(
    message: Any,
    *,
    ns_key: tuple[Any, ...],
    streaming_overlay: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build content blocks for TUI streaming (text + tool calls).

    Tool kwargs are merged in
    :func:`soothe_cli.runtime.parse.tool_call_resolution.materialize_ai_blocks_with_resolved_tools`.
    """
    from langchain_core.messages import AIMessageChunk

    message = _coerce_ai_message_for_blocks(message)
    if not isinstance(message, (AIMessage, AIMessageChunk)):
        return []

    # Root namespace: allow string fallback. Subgraphs: suppress plain string (avoid dup with main).
    allow_plain_string = not ns_key
    raw_blocks = getattr(message, "content_blocks", None)
    blocks: list[dict[str, Any]] = []
    if raw_blocks:
        blocks = _expand_nonstandard_tool_blocks([b for b in raw_blocks if isinstance(b, dict)])
        return materialize_ai_blocks_with_resolved_tools(
            blocks, message, streaming_overlay=streaming_overlay
        )

    raw = getattr(message, "content", None)
    if not allow_plain_string:
        if isinstance(raw, list):
            toolish = [
                b
                for b in raw
                if isinstance(b, dict)
                and b.get("type") in ("tool_call", "tool_call_chunk", "tool_use", "non_standard")
            ]
            if toolish:
                expanded = _expand_nonstandard_tool_blocks(toolish)
                return materialize_ai_blocks_with_resolved_tools(
                    expanded, message, streaming_overlay=streaming_overlay
                )
        return materialize_ai_blocks_with_resolved_tools(
            [], message, streaming_overlay=streaming_overlay
        )
    if isinstance(raw, str) and raw.strip():
        merged = [{"type": "text", "text": raw}]
        return materialize_ai_blocks_with_resolved_tools(
            merged, message, streaming_overlay=streaming_overlay
        )
    if isinstance(raw, list):
        part = _expand_nonstandard_tool_blocks([b for b in raw if isinstance(b, dict)])
        if not part:
            return materialize_ai_blocks_with_resolved_tools(
                [], message, streaming_overlay=streaming_overlay
            )
        return materialize_ai_blocks_with_resolved_tools(
            part, message, streaming_overlay=streaming_overlay
        )
    return materialize_ai_blocks_with_resolved_tools(
        [], message, streaming_overlay=streaming_overlay
    )


# ---------------------------------------------------------------------------
# Stream tool wire
# ---------------------------------------------------------------------------


async def apply_tool_call_wire_update(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    *,
    data: dict[str, Any],
    ns_key: tuple[str, ...],
    pending_tool_calls_lc: dict[str, dict[str, Any]],
    streaming_overlay: dict[str, dict[str, Any]] | None = None,
    ui_coalesce: TurnToolUiCoalescer | None = None,
    file_op_tracker: FileOpTracker | None = None,
) -> bool:
    """Seed pending tool state from a wire tool-call update event (no tool-card UI)."""
    if str(data.get("type", "")) != STREAM_TOOL_CALL_UPDATE:
        return False

    if ns_key and not is_step_card_tool_scope(ns_key=ns_key):
        router.on_subgraph_namespace(ns_key)

    tcid = str(data.get("tool_call_id", "")).strip()
    if not tcid:
        return True

    name = str(data.get("name") or "").strip() or "tool"
    raw_args_field = data.get("args")
    raw_args_stream = ""
    if isinstance(raw_args_field, str):
        raw_args_stream = raw_args_field
    elif raw_args_field is not None:
        try:
            raw_args_stream = json.dumps(raw_args_field, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            raw_args_stream = str(raw_args_field)
    display_args = extract_tool_args_dict(raw_args_field)
    is_step_scope = is_step_card_tool_scope(ns_key=ns_key)
    if not display_args and not should_ingest_tool_for_step_stats(
        is_step_card_scope=is_step_scope,
        tool_name=name,
        tool_call_id=tcid,
        args_meaningful=False,
    ):
        return True

    if ui_coalesce is not None and ui_coalesce.note_wire_apply(
        tcid, display_args or raw_args_field
    ):
        return True

    overlay = streaming_overlay if streaming_overlay is not None else {}
    ts = router.resolve_task_scope(ns_key) if ns_key else None
    merge_id, row_key = (
        (tcid, tcid) if is_step_scope else canonical_subgraph_tool_ids(ns_key, tcid, task_scope=ts)
    )

    overlay_payload = dict(display_args or {})
    for key in {tcid, merge_id, row_key}:
        if not key:
            continue
        if overlay_payload:
            overlay[key] = dict(overlay_payload)
        pending_tool_calls_lc[key] = {
            "name": name,
            "args_str": raw_args_stream
            if raw_args_stream
            else json.dumps(overlay_payload, separators=(",", ":")),
            "is_complete_json": True,
            "emitted": False,
            "is_main": is_step_scope,
        }

    if ns_key and not is_step_card_tool_scope(ns_key=ns_key):
        alias_subgraph_pending_and_overlay(pending_tool_calls_lc, overlay, router, ns_key)

    display_args = merge_tool_display_args(
        merge_id or tcid,
        block_args=display_args,
        streaming_overlay=overlay,
        pending_tool_calls_lc=pending_tool_calls_lc,
        tool_name=name,
    )

    if (
        file_op_tracker is not None
        and name in FILE_CHANGE_TOOLS
        and tool_args_meaningful(display_args)
    ):
        file_tcid = str(merge_id or tcid)
        track_file_operation(file_op_tracker, name, display_args, file_tcid)
        await mount_file_change_preview(
            adapter,
            tool_name=name,
            args=display_args,
            tool_call_id=file_tcid,
            assistant_id=adapter._file_preview_assistant_id,
            file_op_tracker=file_op_tracker,
        )

    if is_step_scope and name == "task":
        if is_inner_subgraph_task_tool_id(tcid):
            return True
        parsed_sid, _, _, _ = parse_unified_tool_call_id(tcid)
        bound_step_id = parsed_sid or router.step_id_for_tool(tcid)
        _ingest_main_task_tool_on_step_card(
            adapter,
            router,
            tcid,
            display_args,
            bound_step_id=bound_step_id,
        )
        return True

    if is_step_scope:
        parsed_sid, _, _, _ = parse_unified_tool_call_id(tcid)
        bound_step_id = parsed_sid or router.step_id_for_tool(tcid)
        # Intake-only wire tools arrive on root ns ``()`` stamped as
        # ``{step}:s:{id}``. Prefer the orphan SubAgent card over the main
        # buffer when that step has no execute step card.
        orphan = _orphan_card_for_tool_call(
            adapter,
            tool_call_id=tcid,
            step_id=str(data.get("step_id") or bound_step_id or ""),
        )
        if orphan is not None and name != "task":
            update_payload = dict(display_args or {})
            if not update_payload and raw_args_stream:
                update_payload = {"_raw": raw_args_stream}
            _ingest_tool_on_display_card(
                adapter,
                orphan,
                display_key=tcid,
                tool_name=name,
                args=update_payload,
                raw_args=raw_args_stream,
            )
            return True
        step_w = _resolve_step_widget_for_tool(
            adapter,
            router,
            bound_step_id=bound_step_id,
            ns_key=ns_key,
        )
        if step_w is not None and name != "task":
            # Bind the execute namespace to this step card so token-usage
            # chunks resolve correctly during parallel waves.
            _register_execute_namespace_binding(
                adapter,
                router,
                ns_key,
                step_id=str(getattr(step_w, "_step_id", "") or bound_step_id),
            )
            update_payload = dict(display_args or {})
            if not update_payload and raw_args_stream:
                update_payload = {"_raw": raw_args_stream}
            _register_main_tool_on_step_card(
                adapter,
                router,
                step_w,
                tcid,
                name,
                update_payload,
                raw_args=raw_args_stream,
            )
            # Explicit Todo ingest: do not rely solely on add_tool_call side effects
            # when coalesce skips a later messages-path refresh.
            if str(name or "").strip() == "write_todos":
                setter = getattr(step_w, "set_todos", None)
                if callable(setter):
                    todos_payload = update_payload.get("todos")
                    if todos_payload is None and raw_args_stream:
                        try:
                            loaded = json.loads(raw_args_stream)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            loaded = None
                        if isinstance(loaded, dict):
                            todos_payload = loaded.get("todos")
                    if todos_payload is not None:
                        setter(todos_payload)
        elif name != "task":
            update_payload = dict(display_args or {})
            if not update_payload and raw_args_stream:
                update_payload = {"_raw": raw_args_stream}
            router.buffer_main_tool(
                tcid,
                name,
                update_payload,
                raw_args=raw_args_stream,
            )
        return True

    _merge_buf, display_key = canonical_subgraph_tool_ids(ns_key, tcid, task_scope=ts)
    if display_key:
        _route_subgraph_tool_call(
            adapter,
            router,
            ns_key=ns_key,
            lookup_id=tcid,
            display_key=display_key,
            tool_name=name,
            args=display_args,
            raw_args=raw_args_stream,
        )
    return True


# ---------------------------------------------------------------------------
# Turn helpers
# ---------------------------------------------------------------------------


def _goal_loop_elapsed_start(
    *,
    goal_loop_start_monotonic: float | None,
    turn_start_monotonic: float | None,
) -> float | None:
    """Return the monotonic anchor for goal-loop elapsed time."""
    if goal_loop_start_monotonic is not None:
        return goal_loop_start_monotonic
    return turn_start_monotonic


async def _sync_goal_completion_thinking_row_time(
    adapter: TextualUIAdapter,
    *,
    goal_loop_start_monotonic: float | None,
    turn_start_monotonic: float | None,
    clarification_pending: bool | None = None,
) -> None:
    """Show goal-loop elapsed time on the thinking row above the input box."""
    if clarification_pending is None:
        clarification_pending = bool(getattr(adapter, "_clarification_pending", False))
    if clarification_pending or not adapter._set_spinner:
        return
    start = _goal_loop_elapsed_start(
        goal_loop_start_monotonic=goal_loop_start_monotonic,
        turn_start_monotonic=turn_start_monotonic,
    )
    if _adapter_has_pending_tools(adapter):
        await adapter._set_spinner(SPINNER_LABEL_TOOLS, turn_start_mono=start)
        return
    await adapter._set_spinner(SPINNER_LABEL_THINKING, turn_start_mono=start)


async def _replace_stale_offloading_spinner(
    adapter: TextualUIAdapter,
    *,
    event_type: str,
    data: dict[str, Any],
    goal_loop_start_monotonic: float | None,
    turn_start_monotonic: float | None,
    clarification_pending: bool | None = None,
) -> None:
    """Replace an offloading spinner when stream progress contradicts it."""
    start = _goal_loop_elapsed_start(
        goal_loop_start_monotonic=goal_loop_start_monotonic,
        turn_start_monotonic=turn_start_monotonic,
    )
    if event_type == STEP_DISPATCH_RETRY_EVENT:
        if not adapter._set_spinner:
            return
        attempt = int(data.get("attempt") or 0)
        max_attempts = int(data.get("max_attempts") or 0)
        hint = f"attempt {attempt}/{max_attempts}" if attempt and max_attempts else None
        await adapter._set_spinner(
            SPINNER_LABEL_RETRYING,
            turn_start_mono=start,
            hint_extra=hint,
        )
        return
    await _sync_goal_completion_thinking_row_time(
        adapter,
        goal_loop_start_monotonic=goal_loop_start_monotonic,
        turn_start_monotonic=turn_start_monotonic,
        clarification_pending=clarification_pending,
    )


def _loop_id_for_remote_state(config: RunnableConfig, daemon_session: Any) -> str:
    """Resolve checkpoint thread id for daemon `loop_state_*` RPCs.

    Prefer `configurable.thread_id` from the stream config; fall back to the
    session's active loop when the config is empty (e.g. edge timing during
    bootstrap).
    """
    loop_id = str((config.get("configurable") or {}).get("thread_id") or "").strip()
    if loop_id:
        return loop_id
    raw = getattr(daemon_session, "loop_id", None)
    return str(raw or "").strip()


def _step_card_tool_count(widget: Any) -> int:
    """Return scope-local tool count for a step card footer."""
    build_index = getattr(widget, "_build_row_index", None)
    if callable(build_index):
        return int(build_index().total_tool_count)
    rows = getattr(widget, "_rows", None)
    if isinstance(rows, list):
        return len(rows)
    return 0


def _ensure_step_card_running_ui(widget: Any) -> None:
    """Apply deferred running UI before completing a step card."""
    if getattr(widget, "_deferred_running", False):
        widget._deferred_running = False  # noqa: SLF001
    if getattr(widget, "_status", "") == "pending":  # noqa: SLF001
        if getattr(widget, "is_mounted", False):
            widget.set_running()  # noqa: SLF001
        else:
            widget._status = "running"  # noqa: SLF001
            widget._start_time = time.time()  # noqa: SLF001
            widget._deferred_running = True  # noqa: SLF001
    elif getattr(widget, "_status", "") == "running":  # noqa: SLF001
        ensure = getattr(widget, "_ensure_running_ui", None)
        if callable(ensure):
            ensure()


def _detach_step_card_from_adapter(
    adapter: TextualUIAdapter,
    step_id: str,
    widget: Any,
    *,
    ns_key: tuple[Any, ...],
    router: StepTaskRouter,
) -> None:
    """Clear namespace and tool bindings for a finished step card."""
    if adapter._step_by_namespace.get(ns_key) is widget:
        adapter._step_by_namespace.pop(ns_key, None)
    stale_tool_ids = [k for k, sw in adapter._tool_to_step.items() if sw is widget]
    for k in stale_tool_ids:
        adapter._tool_to_step.pop(k, None)
    for k, parent in list(adapter._tool_display_by_call_id.items()):
        if parent is widget:
            adapter._tool_display_by_call_id.pop(k, None)


def complete_tracked_step_card(
    adapter: TextualUIAdapter,
    router: StepTaskRouter,
    *,
    step_id: str,
    widget: Any,
    ns_key: tuple[Any, ...],
    success: bool,
    duration_ms: int,
    tool_call_count: int,
    summary: str,
) -> None:
    """Finalize a step card that is still tracked in `_current_step_messages`."""
    _ensure_step_card_running_ui(widget)
    _detach_step_card_from_adapter(adapter, step_id, widget, ns_key=ns_key, router=router)
    widget.set_complete(success, duration_ms, tool_call_count, summary)
    if not ns_key:
        adapter._last_completed_main_step_execute_prose = getattr(
            widget, "last_completed_execute_prose", ""
        )


def _adapter_has_pending_tools(adapter: TextualUIAdapter) -> bool:
    """True while any tool is awaiting a `ToolMessage` on a step card."""
    return bool(adapter._tool_to_step)


async def _maybe_set_running_tools_spinner(
    adapter: TextualUIAdapter,
    *,
    clarification_pending: bool | None = None,
) -> None:
    """Show tool-run feedback on the thinking row when tools are in flight."""
    if clarification_pending is None:
        clarification_pending = bool(getattr(adapter, "_clarification_pending", False))
    if clarification_pending or not adapter._set_spinner:
        return
    if _adapter_has_pending_tools(adapter):
        await adapter._set_spinner(
            SPINNER_LABEL_TOOLS,
            hint_extra=_execute_progress_hint(adapter),
        )


def _execute_progress_hint(adapter: TextualUIAdapter) -> str | None:
    """Return `completed/total` when a multi-step execute wave is active."""
    total = int(getattr(adapter, "_execute_wave_total", 0) or 0)
    if total <= 1:
        return None
    completed = min(int(getattr(adapter, "_execute_wave_completed", 0) or 0), total)
    return f"{completed}/{total}"


async def _maybe_set_thinking_spinner(
    adapter: TextualUIAdapter,
    *,
    clarification_pending: bool | None = None,
) -> None:
    """Reset thinking row when idle, unless blocked on clarification."""
    if clarification_pending is None:
        clarification_pending = bool(getattr(adapter, "_clarification_pending", False))
    if clarification_pending or not adapter._set_spinner:
        return
    if not _adapter_has_pending_tools(adapter):
        await adapter._set_spinner(
            SPINNER_LABEL_THINKING,
            hint_extra=_execute_progress_hint(adapter),
        )


def _reject_step_tool_rows(adapter: TextualUIAdapter) -> None:
    """Mark step-aggregated tool rows rejected and drop pending bindings."""
    for tcid, stw in list(adapter._tool_to_step.items()):
        stw.set_tool_rejected(tcid)
    adapter._tool_to_step.clear()


def _build_interrupted_ai_message(
    pending_text_by_namespace: dict[tuple, str],
    adapter: TextualUIAdapter,
) -> Any:
    """Build an AIMessage capturing interrupted state (text + tool calls).

    Args:
    pending_text_by_namespace: Dict of accumulated text by namespace
    adapter: UI adapter with pending step-aggregated tools.

    Returns:
    AIMessage with accumulated content and tool calls, or None if empty.
    """

    main_ns_key = ()
    accumulated_text = pending_text_by_namespace.get(main_ns_key, "").strip()

    tool_calls: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for step_w in dict.fromkeys(adapter._tool_to_step.values()):
        if hasattr(step_w, "iter_open_tool_calls_for_interrupt"):
            for row in step_w.iter_open_tool_calls_for_interrupt():
                rid = str(row.get("id", ""))
                if rid and rid not in seen_ids:
                    tool_calls.append(row)
                    seen_ids.add(rid)

    if not accumulated_text and not tool_calls:
        return None

    return AIMessage(
        content=accumulated_text,
        tool_calls=tool_calls or [],
    )


def _read_mentioned_file(file_path: Any, max_embed_bytes: int) -> str:
    """Read a mentioned file for inline embedding (sync, for use with to_thread).

    Args:
    file_path: Resolved path to the file.
    max_embed_bytes: Size threshold; larger files get a reference only.

    Returns:
    Markdown snippet with the file content or a size-exceeded reference.
    """
    file_size = file_path.stat().st_size
    if file_size > max_embed_bytes:
        size_kb = file_size // 1024
        return (
            f"\n### {file_path.name}\n"
            f"Path: `{file_path}`\n"
            f"Size: {size_kb}KB (too large to embed, "
            "use read_file tool to view)"
        )
    content = file_path.read_text(encoding="utf-8")
    return f"\n### {file_path.name}\nPath: `{file_path}`\n```\n{content}\n```"


async def _try_mount_instant_loop_assistant_phase(
    adapter: TextualUIAdapter,
    *,
    message: Any,
    blocks: list[Any],
    ns_key: tuple[Any, ...],
    is_main_agent: bool,
    suppress_main_agent_assistant_text: bool,
    pending_text_by_namespace: dict[tuple[Any, ...], str],
    assistant_message_by_namespace: dict[tuple[Any, ...], Any],
    router: Any,
    ev_stats: Any,
    clarification_pending: bool,
) -> bool:
    """Mount single-chunk loop-tagged assistant text; return True when handled."""
    phase = assistant_output_phase(message)
    if phase not in _INSTANT_LOOP_ASSISTANT_PHASES or not is_main_agent:
        return False
    if suppress_main_agent_assistant_text:
        return True
    text = "\n".join(
        str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text"
    )
    if not text.strip():
        return True
    ev_stats.text_chunks += 1
    pending_text = pending_text_by_namespace.get(ns_key, "")
    if pending_text:
        await _flush_assistant_text_ns(
            adapter,
            pending_text,
            ns_key,
            assistant_message_by_namespace,
            router=router,
        )
        pending_text_by_namespace[ns_key] = ""
        assistant_message_by_namespace.pop(ns_key, None)
    current_msg = assistant_message_by_namespace.get(ns_key)
    if current_msg is not None:
        if text:
            await current_msg.append_content(text)
            if adapter._sync_message_content and current_msg.id:
                adapter._sync_message_content(current_msg.id, current_msg._content)
        await current_msg.stop_stream()
        if adapter._set_active_message:
            adapter._set_active_message(None)
        await _maybe_set_thinking_spinner(adapter, clarification_pending=clarification_pending)
        return True

    repaired = RendererBase.repair_concatenated_output(text)
    output_widget = AssistantMessage(
        id=f"asst-{uuid.uuid4().hex[:8]}",
    )
    await adapter._mount_message(output_widget)
    assistant_message_by_namespace[ns_key] = output_widget
    if repaired:
        await output_widget.append_content(repaired)
    await output_widget.stop_stream()
    if adapter._sync_message_content and output_widget.id:
        adapter._sync_message_content(output_widget.id, output_widget._content)
    if adapter._set_active_message:
        adapter._set_active_message(None)
    await _maybe_set_thinking_spinner(adapter, clarification_pending=clarification_pending)
    return True


async def _finalize_goal_completion_stream(
    adapter: TextualUIAdapter,
    stream_msg: AssistantMessage,
    *,
    ns_key: tuple[Any, ...],
    goal_completion_stream_by_namespace: dict[tuple[Any, ...], AssistantMessage],
    assistant_message_by_namespace: dict[tuple[Any, ...], Any],
    extra_text: str,
    goal_loop_start_monotonic: float | None = None,
    turn_start_monotonic: float | None = None,
) -> None:
    """Stop the goal_completion `AssistantMessage` stream and record it under `ns_key`."""
    if not getattr(stream_msg, "_streaming_active", False):
        return
    if extra_text and extra_text not in getattr(stream_msg, "_content", ""):
        await stream_msg.append_content(extra_text)
    await stream_msg.stop_stream()
    if adapter._sync_message_content and stream_msg.id:
        adapter._sync_message_content(stream_msg.id, stream_msg._content)
    goal_completion_stream_by_namespace.pop(ns_key, None)
    assistant_message_by_namespace[ns_key] = stream_msg
    adapter._goal_completion_mounted_this_turn = True
    if adapter._set_active_message:
        adapter._set_active_message(None)
    await _sync_goal_completion_thinking_row_time(
        adapter,
        goal_loop_start_monotonic=goal_loop_start_monotonic,
        turn_start_monotonic=turn_start_monotonic,
    )


async def _finalize_goal_completion_streams(
    adapter: TextualUIAdapter,
    *,
    goal_completion_stream_by_namespace: dict[tuple[Any, ...], AssistantMessage],
    assistant_message_by_namespace: dict[tuple[Any, ...], Any],
    goal_loop_start_monotonic: float | None,
    turn_start_monotonic: float | None,
) -> None:
    """Finalize all in-flight goal-completion cards."""
    if not goal_completion_stream_by_namespace:
        return
    await asyncio.gather(
        *[
            _finalize_goal_completion_stream(
                adapter,
                stream_msg,
                ns_key=ns_key,
                goal_completion_stream_by_namespace=goal_completion_stream_by_namespace,
                assistant_message_by_namespace=assistant_message_by_namespace,
                extra_text="",
                goal_loop_start_monotonic=goal_loop_start_monotonic,
                turn_start_monotonic=turn_start_monotonic,
            )
            for ns_key, stream_msg in list(goal_completion_stream_by_namespace.items())
        ]
    )


async def _handle_interrupt_cleanup(
    *,
    adapter: TextualUIAdapter,
    config: RunnableConfig,
    daemon_session: Any,  # noqa: ANN401  # TuiDaemonSession
    pending_text_by_namespace: dict[tuple, str],
    turn_stats: SessionStats,
    start_time: float,
    app_exiting: bool = False,
) -> None:
    """Shared cleanup for CancelledError and KeyboardInterrupt.

    Args:
    adapter: UI adapter with display callbacks.
    config: Runnable config with loop_id mapped to thread_id in configurable.
    daemon_session: Active daemon websocket session; also receives `/cancel`
    so the in-flight query stops (Ctrl+C / Esc; `detach` is quit-only).
    pending_text_by_namespace: Accumulated text per namespace.
    turn_stats: Stats for the current turn.
    start_time: Monotonic timestamp when the turn began.
    app_exiting: When `True` (TUI quit), skip daemon RPC — disconnect
    cleanup runs immediately afterward.
    """
    import time

    # Clear active message immediately so it won't block pruning.
    # If we don't do this, the store still thinks it's active and protects
    # from pruning, which breaks get_messages_to_prune(), potentially
    # blocking all future pruning.
    if adapter._set_active_message:
        adapter._set_active_message(None)

    # Hide spinner (may still show a stale status if interrupted)
    if adapter._set_spinner:
        await adapter._set_spinner(None)

    interrupted_msg = _build_interrupted_ai_message(pending_text_by_namespace, adapter)

    # Save accumulated state before marking tools as rejected (best-effort).
    # State update failures shouldn't prevent cleanup.
    # Use shorter timeout (2s) during interrupt cleanup to avoid blocking cancel.
    if not app_exiting:
        try:
            cancellation_msg = HumanMessage(
                content="[SYSTEM] Task interrupted by user. Previous operation was cancelled."
            )
            loop_id = _loop_id_for_remote_state(config, daemon_session)
            if loop_id:
                # Attribute the write to the soothe_deepagents ``model`` node — the owner of
                # the ``messages`` channel — so LangGraph does not raise
                # ``Ambiguous update, specify as_node`` when multiple nodes have
                # checkpointed at the current version (e.g. tool node + model node).
                if interrupted_msg:
                    await daemon_session.aupdate_loop_state(
                        loop_id,
                        {"messages": [interrupted_msg.model_dump()]},
                        timeout=2.0,
                        as_node="model",
                    )
                await daemon_session.aupdate_loop_state(
                    loop_id,
                    {"messages": [cancellation_msg.model_dump()]},
                    timeout=2.0,
                    as_node="model",
                )
        except Exception:
            logger.warning("Failed to save interrupted state", exc_info=True)

    # Mark tools as rejected AFTER saving state
    _reject_step_tool_rows(adapter)

    tree = adapter._goal_tree_message
    interrupt_label = STREAM_CANCELLED_MESSAGE
    adapter._sync_goal_tree_live_stats()
    if tree is not None:
        tree.set_interrupted(interrupt_label)
        interrupt_label = tree.interrupted_status_label(interrupt_label)
    for step_msg in list(adapter._current_step_messages.values()):
        step_msg.set_interrupted(interrupt_label)
    _clear_adapter_step_tool_registry(adapter)

    adapter._last_completed_main_step_execute_prose = ""
    adapter._last_main_flushed_assistant_prose = ""

    # Keep the token count marked stale whenever interrupted state was captured,
    # including tool-only turns after assistant text was already flushed.
    approximate = interrupted_msg is not None

    turn_stats.wall_time_seconds = time.monotonic() - start_time
    if not app_exiting:
        await _report_and_persist_tokens(
            adapter,
            config,
            shield=True,
            approximate=approximate,
            daemon_session=daemon_session,
            turn_stats=turn_stats,
        )

    # Ensure the daemon-side query is cancelled, not detached (detach is quit-only).
    if not app_exiting:
        client = getattr(daemon_session, "_client", None)
        if client is not None and not client.is_connected:
            logger.debug("Skipping daemon cancel — connection already closed")
        else:
            try:
                await daemon_session.cancel_remote_query()
                logger.info("Sent cancel to daemon during interrupt cleanup")
            except ConnectionError:
                logger.debug("Daemon connection closed before cancel during interrupt cleanup")
            except Exception:
                logger.warning(
                    "Failed to send cancel to daemon during interrupt cleanup",
                    exc_info=True,
                )


async def _persist_loop_token_total(
    config: RunnableConfig,
    tokens: int,
    *,
    daemon_session: Any,  # noqa: ANN401  # TuiDaemonSession
) -> None:
    """Best-effort persist of accumulated loop token usage into remote loop state."""
    try:
        loop_id = _loop_id_for_remote_state(config, daemon_session)
        if loop_id:
            await daemon_session.aupdate_loop_state(loop_id, {"total_tokens_used": tokens})
    except Exception:  # non-critical; stale count on resume is acceptable
        logger.warning(
            "Failed to persist loop token total=%d; count may be stale on resume",
            tokens,
            exc_info=True,
        )


async def _report_and_persist_tokens(
    adapter: TextualUIAdapter,
    config: RunnableConfig,
    *,
    daemon_session: Any,  # noqa: ANN401  # TuiDaemonSession
    shield: bool = False,
    approximate: bool = False,
    turn_stats: SessionStats | None = None,
) -> None:
    """Accumulate turn usage into the loop total and best-effort persist."""
    stats = turn_stats or SessionStats()
    input_tokens = stats.input_tokens
    output_tokens = stats.output_tokens

    if input_tokens or output_tokens:
        if adapter._on_turn_tokens:
            adapter._on_turn_tokens(
                input_tokens,
                output_tokens,
                approximate=approximate,
            )
    else:
        # Stream chunks carried no usage (providers that ignore
        # `stream_options.include_usage`), but authoritative lifecycle
        # events may still have raised `_loop_goal_run_tokens` for this
        # goal. Fold it into the baseline so the accumulated total survives
        # the turn boundary — including the interrupt path — instead of
        # being silently dropped when `_begin_loop_turn_tokens` resets the
        # per-goal counter on the next turn. `_on_turn_tokens(0, 0)` commits
        # max(stream_total, goal_run), which is exactly that value, and
        # early-returns when nothing was learned.
        if adapter._on_turn_tokens:
            adapter._on_turn_tokens(0, 0, approximate=approximate)
        if not approximate:
            current_total = adapter._get_loop_token_total() if adapter._get_loop_token_total else 0
            if current_total <= 0:
                loop_id = _loop_id_for_remote_state(config, daemon_session)
                estimated = await fetch_conversation_token_count(daemon_session, loop_id)
                if estimated and adapter._seed_loop_token_from_checkpoint:
                    adapter._seed_loop_token_from_checkpoint(estimated, approximate=True)
        elif adapter._on_refresh_token_displays:
            adapter._on_refresh_token_displays(approximate=approximate)

    persist_tokens = adapter._get_loop_token_total() if adapter._get_loop_token_total else 0
    if persist_tokens <= 0 and (input_tokens or output_tokens):
        persist_tokens = input_tokens + output_tokens

    if persist_tokens > 0:
        if shield:
            try:
                await _persist_loop_token_total(
                    config,
                    persist_tokens,
                    daemon_session=daemon_session,
                )
            except (Exception, asyncio.CancelledError):
                logger.debug(
                    "Token persist suppressed during interrupt cleanup",
                    exc_info=True,
                )
        else:
            await _persist_loop_token_total(
                config,
                persist_tokens,
                daemon_session=daemon_session,
            )

    loop_id = _loop_id_for_remote_state(config, daemon_session)
    if adapter._get_loop_token_breakdown:
        baseline, goal_run, display_total = adapter._get_loop_token_breakdown()
    else:
        display_total = (
            adapter._get_loop_token_total()
            if adapter._get_loop_token_total
            else input_tokens + output_tokens
        )
        baseline = 0
        goal_run = display_total
    adapter._token_event_trace.finish_turn(
        loop_id=loop_id,
        baseline=baseline,
        goal_run=goal_run,
        display_total=display_total,
        turn_input=input_tokens,
        turn_output=output_tokens,
        approximate=approximate,
    )


async def _flush_assistant_text_ns(
    adapter: TextualUIAdapter,
    text: str,
    ns_key: tuple,
    assistant_message_by_namespace: dict[tuple, Any],
    *,
    router: StepTaskRouter | None = None,
) -> None:
    """Flush accumulated assistant text for a specific namespace.

    Finalizes the streaming state on the assistant card.
    If no message exists yet, creates one with the full content.
    """
    repaired_text = RendererBase.repair_concatenated_output(text)
    ts_card = router.resolve_task_scope(ns_key) if router is not None and ns_key else None
    subagent_type = str(ts_card[1] or "").strip() if ts_card else ""
    repaired_text = format_subagent_task_assistant_for_display(
        repaired_text,
        subagent_type=subagent_type or None,
    )
    if not repaired_text.strip():
        return

    if ts_card and ts_card[0]:
        target = _display_target_for_task_scope(adapter, ts_card)
        if target is not None:
            append = getattr(target, "append_subagent_activity", None)
            if callable(append):
                if _is_orphan_subagent_card(target):
                    append(repaired_text.strip())
                else:
                    append(repaired_text.strip(), task_tool_call_id=str(ts_card[0]))
            return
        # Suppress standalone AssistantMessage for all subagent tasks —
        # only goal_completion surfaces the final result.
        return

    current_msg = assistant_message_by_namespace.get(ns_key)
    if current_msg is None:
        # No message was created during streaming - create one with full content
        msg_id = f"asst-{uuid.uuid4().hex[:8]}"
        current_msg = AssistantMessage(repaired_text, id=msg_id)
        await adapter._mount_message(current_msg)
        await current_msg.write_initial_content()
        assistant_message_by_namespace[ns_key] = current_msg
    else:
        # Stop the stream to finalize the content
        await current_msg.stop_stream()
        # Sync repaired text for persistence without re-rendering: stop_stream
        # already painted themed markdown; a second update can disturb fences/tables.
        if repaired_text != current_msg._content:
            current_msg._content = repaired_text

    # When the AssistantMessage was first mounted and recorded in the
    # MessageStore, it had empty content (streaming hadn't started yet).
    # Now that streaming is done, the widget holds the full text in
    # `_content`, but the store's MessageData still has `content=""`.
    # If the message is later pruned and re-hydrated, `to_widget()` would
    # recreate it from that stale empty string. This call copies the
    # widget's final content back into the store so re-hydration works.
    if adapter._sync_message_content and current_msg.id:
        adapter._sync_message_content(current_msg.id, current_msg._content)

    if not ns_key:
        adapter._last_main_flushed_assistant_prose = _tui_main_assistant_body_for_dedupe(
            getattr(current_msg, "_content", "") or ""
        )

    # Clear active message since streaming is done
    if adapter._set_active_message:
        adapter._set_active_message(None)


# ---------------------------------------------------------------------------
# Turn execution
# ---------------------------------------------------------------------------


def _snapshot_turn_event_stats(
    ev_stats: TurnEventStats,
    daemon_session: Any,  # noqa: ANN401
) -> TurnEventStats:
    """Return turn + daemon transport counters without mutating `ev_stats`."""
    snapshot = TurnEventStats()
    snapshot.merge(ev_stats)
    if daemon_session is not None:
        snapshot.merge(daemon_session.turn_event_stats)
    return snapshot


def _warn_inbound_dropped(ev_stats: TurnEventStats) -> None:
    if ev_stats.inbound_dropped > 0:
        logger.warning(
            "Stream degraded during turn: %d inbound frame(s) dropped "
            "(response may be incomplete; try /resume or re-run)",
            ev_stats.inbound_dropped,
        )


def _log_goal_completed_event_stats(
    ev_stats: TurnEventStats,
    turn_stats: SessionStats,
    daemon_session: Any,  # noqa: ANN401
    *,
    status: str,
    goal_progress: str,
    total_steps: int,
    elapsed_seconds: float,
) -> None:
    """Emit a structured goal-completion summary to `cli.log`."""
    snapshot = _snapshot_turn_event_stats(ev_stats, daemon_session)
    _warn_inbound_dropped(snapshot)
    logger.info(
        "%s",
        format_cli_log_event(
            build_goal_completed_log_event(
                snapshot,
                status=status,
                goal_progress=goal_progress,
                total_steps=total_steps,
                elapsed_seconds=elapsed_seconds,
            )
        ),
    )


def _log_turn_event_stats(
    ev_stats: TurnEventStats,
    turn_stats: SessionStats,
    daemon_session: Any,  # noqa: ANN401
) -> None:
    """Merge daemon-side counters and emit final turn summary to `cli.log`."""
    snapshot = _snapshot_turn_event_stats(ev_stats, daemon_session)
    turn_stats.event_stats = snapshot
    _warn_inbound_dropped(snapshot)
    logger.info(
        "%s",
        format_cli_log_event(
            build_turn_finished_log_event(
                snapshot,
                wall_seconds=turn_stats.wall_time_seconds,
            )
        ),
    )


def _is_auto_follow_on(follow_on: Any) -> bool:  # noqa: ANN401
    """Report whether a completed event's follow-on executes without user confirm.

    Mirrors the daemon's park branch (``confirmation`` defaults to ``auto``
    when absent): an auto handoff (plan approve) enqueues its goal as soon as
    the producing stream ends, while a user-confirmed handoff parks in the
    daemon until the client follow-up bar confirms it.
    """
    return isinstance(follow_on, dict) and str(follow_on.get("confirmation") or "auto") != "user"


def _follow_up_bar_due(adapter: TextualUIAdapter, *, skip_safety_net: bool) -> bool:
    """Report whether the ended turn must mount the follow-up bar.

    The bar is the terminal surface of a parked user-confirmed handoff
    (``adapter._pending_follow_on``, set from the ``completed`` event
    regardless of interaction mode — ask verdicts and execute-origin
    clarification answers produce them alike). It mounts when the goal
    completion surfaced this turn and no clarification still holds the
    loop: a suspended loop keeps its question card as the surface, and a
    skipped safety net means the turn never reached a clean terminal.
    """
    return bool(
        not skip_safety_net
        and not getattr(adapter, "_clarification_pending", False)
        and adapter._goal_completion_mounted_this_turn
        and adapter._pending_follow_on
    )


async def _release_stale_clarification_state(adapter: TextualUIAdapter) -> bool:
    """Release clarification/HITL state orphaned by a goal that just terminated.

    A clarification/tool-approval card can outlive its turn when the goal later
    terminates without the operator answering through the card (answered as a
    new goal, cancelled, or the ask consumed server-side). The unsubmitted
    widget keeps ``_has_active_qa_widget()`` True, which latches
    ``_queue_drain_blocked()`` and permanently parks locally queued goals in
    the "submitted" state (loop 4e55 incident: queued goals stayed queued
    forever after the last goal completed). Once the loop reaches its terminal
    boundary no answer is owed, so every live card is voided and the pending
    answer flag is cleared.

    Returns True when any state changed (so stream-local mirrors can sync).
    """
    changed = False
    if getattr(adapter, "_clarification_pending", False):
        changed = True
    adapter._clarification_pending = False
    adapter._clarification_answers_pending = None

    by_step = getattr(adapter, "_clarification_input_by_step", None)
    if by_step:
        stale = [
            (key, widget)
            for key, widget in list(by_step.items())
            if not getattr(widget, "_submitted", False)
        ]
        for key, widget in stale:
            by_step.pop(key, None)
            changed = True
            void = getattr(widget, "void_stale", None)
            if callable(void):
                try:
                    void()
                except Exception:  # noqa: BLE001
                    logger.debug("void_stale failed for %s", key, exc_info=True)
            dock = getattr(adapter, "_approval_dock", None)
            pop = getattr(dock, "pop_card", None) if dock is not None else None
            if callable(pop):
                try:
                    await pop(widget)
                except Exception:  # noqa: BLE001
                    logger.debug("dock.pop_card failed for %s", key, exc_info=True)
    return changed


def _should_show_clarification_prompt(
    *, event_data: dict[str, Any], fallback_mode: str | None
) -> bool:
    """Return True when TUI should show the interactive clarification card.

    `manual` gates and `auto_confirm` proposals (IG-SLP-017: a veritas answer
    awaiting the human's confirmation) both render the card. In plain `auto`
    mode clarifications are resolved by policy without a human-visible card.
    """
    mode = event_data.get("mode")
    if isinstance(mode, str) and mode.strip():
        normalized = mode.strip().lower()
    elif isinstance(fallback_mode, str) and fallback_mode.strip():
        normalized = fallback_mode.strip().lower()
    else:
        normalized = "auto"
    if normalized not in {"auto", "manual", "auto_confirm"}:
        normalized = "auto"
    return normalized in {"manual", "auto_confirm"}


def _auto_answer_of(data: dict[str, Any]) -> list[str] | None:
    """Veritas proposal on a `clarification_requested` event, if well-formed."""
    mode = str(data.get("mode") or "").strip().lower()
    raw = data.get("auto_answer")
    if mode != "auto_confirm" or not isinstance(raw, list) or not raw:
        return None
    answers = [str(a).strip() for a in raw]
    return answers if all(answers) else None


def _auto_confidence_of(data: dict[str, Any]) -> float | None:
    raw = data.get("confidence")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return None


def _confirm_timeout_of(data: dict[str, Any]) -> float:
    raw = data.get("confirm_timeout_s")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return 0.0


async def _mount_manual_clarification_input(
    adapter: TextualUIAdapter,
    *,
    questions: list,
    origin_node: str = "",
    plan_path: str = "",
    plan_markdown: str = "",
    step_id: str = "",
    auto_answer: list[str] | None = None,
    auto_confidence: float | None = None,
    confirm_timeout_s: float = 0.0,
) -> str:
    """Mount (or reuse) the inline clarification answer widget.

    Reuses an existing widget for the same `origin_node` (including one already
    submitted) to avoid duplicate cards on late re-emits. Otherwise resolves a
    target step id from the wire event, a running step card, an active orphan
    SubAgent card, or a synthetic key from `origin_node`.

    Returns:
        The step/key used for `adapter._clarification_input_by_step`.
    """
    # Determine whether questions are structured (dict with "options") or plain.
    is_structured = bool(questions) and isinstance(questions[0], dict) and "options" in questions[0]
    is_hitl = origin_node in ("plan_mode_review", "tool_approval")
    # Preserve structured dicts; filter by question text for structured, by str for plain.
    questions_list = [
        q
        for q in questions
        if (q.get("question", "").strip() if isinstance(q, dict) else str(q).strip())
    ]
    if not questions_list:
        return ""

    # Reuse an already-mounted widget for this origin so a late re-emit does
    # not mount a duplicate. When the wire event carries a step_id, scope reuse
    # to the same step so a stale (already-answered) card from a prior step
    # does not suppress a fresh approval prompt for a different step.
    target_origin = str(origin_node or "").strip()
    incoming_step = str(step_id or "").strip()
    for _key, _w in adapter._clarification_input_by_step.items():
        if getattr(_w, "_origin_node", "") != target_origin:
            continue
        if incoming_step and getattr(_w, "_step_id", "") != incoming_step:
            continue
        if auto_answer and not getattr(_w, "_submitted", False):
            # A later re-announce carrying the veritas proposal upgrades the
            # already-mounted card into its confirm state.
            _w.arm_auto_confirm(auto_answer, auto_confidence, confirm_timeout_s)
        return _key

    target_step_id = str(step_id or "").strip()
    if target_step_id and target_step_id in adapter._current_step_messages:
        adapter._current_step_messages[target_step_id].set_awaiting_clarification()
    else:
        target_step_id = ""
        for sid, step_widget in adapter._current_step_messages.items():
            if step_widget._status == "running":  # noqa: SLF001
                step_widget.set_awaiting_clarification()
                target_step_id = sid
                break
    if not target_step_id:
        orphan = _first_active_orphan_card(adapter)
        if orphan is not None:
            target_step_id = (
                str(getattr(orphan, "_step_id", "") or "").strip()
                or str(getattr(orphan, "_invocation_id", "") or "").strip()
            )
    if not target_step_id:
        target_step_id = str(origin_node or "").strip() or "clarification"

    existing = adapter._clarification_input_by_step.get(target_step_id)
    if existing is None:
        widget_id = f"clarify-{uuid.uuid4().hex[:8]}"
        from soothe_cli.tui.widgets.messages.structured_ask_user import (
            StructuredAskUserWidget,
        )

        # HITL: find the Refine/Edit option index for the comment field.
        comment_option_index = None
        if is_hitl and is_structured:
            opts = questions_list[0].get("options", []) if questions_list else []
            for i, opt in enumerate(opts):
                label = (opt.get("label", "") if isinstance(opt, dict) else "").lower()
                if label in ("refine", "edit"):
                    comment_option_index = i
                    break

        input_widget = StructuredAskUserWidget(
            step_id=target_step_id,
            questions=questions_list,
            origin_node=str(origin_node or ""),
            widget_id=widget_id,
            id=widget_id,
            degraded=not is_structured,
            body_markdown=str(plan_markdown or "") if is_hitl else None,
            body_path=str(plan_path or "") if is_hitl else None,
            allow_custom=not is_hitl,
            comment_option_index=comment_option_index,
            auto_answer=auto_answer if is_structured else None,
            auto_confidence=auto_confidence,
            confirm_timeout_s=confirm_timeout_s,
        )
        adapter._clarification_input_by_step[target_step_id] = input_widget
        dock = getattr(adapter, "_approval_dock", None)
        if dock is not None:
            # IG-CLNT-005: pin the card in the approval dock instead of the
            # transcript so it survives message flushes and queues head-first.
            await dock.push_card(input_widget)
        else:
            mount_result = adapter._mount_message(input_widget)
            if mount_result is not None:
                await mount_result
    return target_step_id


async def execute_task_textual(
    user_input: str,
    assistant_id: str | None,
    session_state: Any,  # noqa: ANN401  # Dynamic session state type
    adapter: TextualUIAdapter,
    image_tracker: MediaTracker | None = None,
    context: CLIContext | None = None,
    *,
    daemon_session: Any,  # noqa: ANN401  # TuiDaemonSession
    sandbox_type: str | None = None,
    workspace: str | None = None,
    turn_stats: SessionStats | None = None,
    skip_daemon_send_turn: bool = False,
    clarification_mode: str | None = None,
    sticky_preferred_subagent: str | None = None,
    interaction_mode: str | None = None,
    autopilot_rail_id: str | None = None,
    is_shutting_down: Callable[[], bool] | None = None,
) -> SessionStats:
    """Execute a task with output directed to Textual UI."""
    from langchain_core.messages import AIMessageChunk

    if daemon_session is None:
        raise RuntimeError("execute_task_textual requires daemon_session")

    presentation = PresentationEngine()

    # Parse file mentions and inject content if any — defer blocking I/O
    prompt_text, mentioned_files = await asyncio.to_thread(parse_file_mentions, user_input)

    # Max file size to embed inline (256KB, matching mistral-vibe)
    # Larger files get a reference instead - use read_file tool to view them
    max_embed_bytes = 256 * 1024

    if mentioned_files:
        context_parts = [prompt_text, "\n\n## Referenced Files\n"]
        for file_path in mentioned_files:
            try:
                part = await asyncio.to_thread(_read_mentioned_file, file_path, max_embed_bytes)
                context_parts.append(part)
            except Exception as e:  # noqa: BLE001  # Resilient adapter error handling
                context_parts.append(f"\n### {file_path.name}\n[Error reading file: {e}]")
        final_input = "\n".join(context_parts)
    else:
        final_input = prompt_text

    # Snapshot image attachments for the wire turn. (Videos keep input
    # placeholders for UX; the daemon attachment channel is image-only today.)
    images_to_send = image_tracker.get_images() if image_tracker else []

    loop_id = session_state.loop_id
    config = build_stream_config(
        loop_id,
        assistant_id,
        sandbox_type=sandbox_type,
        workspace=workspace,
    )

    if turn_stats is None:
        turn_stats = SessionStats()
    ev_stats = TurnEventStats()
    ev_stats.latency = TurnLatencyStats(turn_start_monotonic=time.monotonic())
    start_time = time.monotonic()
    goal_completed_logged = False

    # Warn if token display callbacks are only partially wired.
    token_cbs = (
        adapter._on_turn_tokens,
        adapter._get_loop_token_total,
        adapter._on_refresh_token_displays,
        adapter._apply_authoritative_loop_tokens,
    )
    if any(token_cbs) and not all(token_cbs):
        logger.warning(
            "Token callbacks partially wired (turn=%s, total=%s, refresh=%s, "
            "authoritative=%s); token display may behave inconsistently",
            adapter._on_turn_tokens is not None,
            adapter._get_loop_token_total is not None,
            adapter._on_refresh_token_displays is not None,
            adapter._apply_authoritative_loop_tokens is not None,
        )

    # Snapshot the clarification-answer flag *before* showing the spinner so
    # we can skip the default "Thinking" label when the caller already set
    # "Submitting" (plan-review action). The stream will replace it with a
    # real phase label once events arrive. Clearing the persisted flag here
    # also prevents the next turn from double-sending the answer.
    sending_clarification_answer = bool(getattr(adapter, "_clarification_pending", False))
    pending_clarification_answers: list[str] | None = None
    if sending_clarification_answer:
        adapter._clarification_pending = False
        raw_answers = getattr(adapter, "_clarification_answers_pending", None)
        if isinstance(raw_answers, list) and raw_answers:
            pending_clarification_answers = list(raw_answers)
        adapter._clarification_answers_pending = None

    # Store interaction mode on the adapter BEFORE the first spinner update so
    # mode-aware labels ("Planning (read-only)") apply from turn start; step
    # card titles also read it for [Plan]/[Ask] prefixes.
    adapter.interaction_mode = interaction_mode

    # Show spinner — but don't clobber the "Submitting" label the caller set
    # when this turn is a clarification answer (plan-review resume).
    if adapter._set_spinner and not sending_clarification_answer:
        await adapter._set_spinner(SPINNER_LABEL_THINKING)

    file_op_tracker = FileOpTracker(assistant_id=assistant_id)
    adapter._file_preview_assistant_id = assistant_id
    adapter._file_change_previews_shown.clear()
    adapter._file_change_widgets.clear()
    router = adapter._step_router
    router.reset_turn()
    adapter._execute_wave_total = 0
    adapter._execute_wave_completed = 0
    adapter._token_event_trace.reset()
    if adapter._on_begin_loop_turn_tokens:
        adapter._on_begin_loop_turn_tokens()
    ui_coalesce = TurnToolUiCoalescer()
    adapter._goal_completion_mounted_this_turn = False
    adapter._pending_follow_on = None
    adapter._goal_tree_message = None
    tool_call_buffers: dict[str | int, dict] = {}
    # Streaming tool-call args (``tool_call_chunks``) — mirrors EventProcessor /
    pending_tool_calls_lc: dict[str, dict[str, Any]] = {}
    last_active_tool_call_id: str = ""  # For orphan chunk attachment
    streaming_overlay: dict[str, dict[str, Any]] = {}

    # Track pending text and assistant messages PER NAMESPACE to avoid interleaving
    # when multiple subagents stream in parallel
    pending_text_by_namespace: dict[tuple, str] = {}
    assistant_message_by_namespace: dict[tuple, Any] = {}
    goal_completion_stream_by_namespace: dict[tuple, AssistantMessage] = {}
    goal_loop_start_monotonic: float | None = None
    task_loop_assistant_by_tcid: dict[str, str] = {}

    # Drop tracker state after snapshotting attachments for this turn.
    if image_tracker:
        image_tracker.clear()

    # Track summarization lifecycle so spinner status and notification stay in sync.
    summarization_in_progress = False
    # Per-turn mirror of the adapter-scoped clarification flag (RFC-622 /
    # RFC-623). Set when ``soothe.loop.clarification.requested`` /
    # ``soothe.loop.clarification.deferred`` arrive and cleared on
    # ``soothe.loop.clarification.answered``. The local copy gates the
    # stream-end safety net; the persisted adapter flag is what the next turn
    # reads to decide whether to attach ``clarification_answer=True``. The
    # persisted flag was snapshotted to ``sending_clarification_answer``
    # above (before the spinner show) and cleared there.
    clarification_pending = False

    try:
        if skip_daemon_send_turn:
            chunk_source = daemon_session.iter_turn_chunks(
                idle_timeout_s=_ATTACH_ONLY_IDLE_TIMEOUT_S
            )
        else:
            subagent_name, routed_text = parse_subagent_from_input(final_input)
            if subagent_name is None and sticky_preferred_subagent:
                subagent_name = sticky_preferred_subagent
            # One-shot mode prefix (composer_mode.parse_mode_prefix_from_input):
            # a leading `/plan`/`/ask` token overrides the sticky composer
            # mode for this turn and is stripped from the wire text. Without
            # this, `/plan <prompt>` reached the daemon as literal text in
            # agent mode (the headless command_router path stripped it, the
            # TUI path did not).
            prefix_mode, prefix_text = parse_mode_prefix_from_input(routed_text)
            if prefix_mode is not None:
                interaction_mode = prefix_mode
                routed_text = prefix_text
                adapter.interaction_mode = interaction_mode
            ctx_model = context.get("model") if context else None
            raw_mp = context.get("model_params") if context else None
            mp = raw_mp if isinstance(raw_mp, dict) else None
            ctx_profile = context.get("router_profile") if context else None
            image_attachments: list[dict[str, str]] | None = None
            if images_to_send:
                image_attachments = [
                    {
                        "mime_type": f"image/{img.format}",
                        "data": img.base64_data,
                    }
                    for img in images_to_send
                ]
            await daemon_session.send_turn(
                routed_text,
                preferred_subagent=subagent_name,
                model=ctx_model if isinstance(ctx_model, str) and ctx_model.strip() else None,
                model_params=mp,
                router_profile=(
                    ctx_profile if isinstance(ctx_profile, str) and ctx_profile.strip() else None
                ),
                attachments=image_attachments,
                clarification_mode=clarification_mode,
                interaction_mode=interaction_mode,
                clarification_answer=sending_clarification_answer,
                clarification_answers=pending_clarification_answers,
                autopilot_rail_id=autopilot_rail_id,
            )
            chunk_source = daemon_session.iter_turn_chunks()

        prep_state = TurnPrepareState(
            ev_stats=ev_stats,
            presentation=presentation,
        )

        async def _apply_turn_chunk(prepared: PreparedTurnChunk | None) -> None:
            nonlocal last_active_tool_call_id
            nonlocal summarization_in_progress
            nonlocal clarification_pending
            nonlocal goal_completed_logged
            nonlocal goal_loop_start_monotonic
            if prepared is None or prepared.skip:
                return
            for _chunk_once in (0,):
                try:
                    current_stream_mode = prepared.mode
                    data = prepared.data
                    ns_key = prepared.namespace

                    # Root graph uses namespace ``()``; delegated subgraphs use non-empty
                    # namespaces. Assistant *text* from subgraphs is suppressed (avoid duplicate
                    # prose with main). Tool stats attach to step cards on the main graph only.
                    is_main_agent = ns_key == ()
                    is_step_scope = is_step_card_tool_scope(ns_key=ns_key)
                    suppress_subgraph_assistant_text = not is_main_agent
                    suppress_main_agent_assistant_text = False

                    # LangGraph ``updates`` are unused for step cards (execute
                    # avoids them; Todo comes from ``write_todos`` tool args).
                    if current_stream_mode == "updates":
                        continue

                    # Handle MESSAGES stream - for content and tool calls
                    elif current_stream_mode == "messages":
                        if not isinstance(data, (list, tuple)) or len(data) != 2:  # noqa: PLR2004
                            logger.debug(
                                "Skipping non-pair message data: type=%s",
                                type(data).__name__,
                            )
                            continue

                        if prepared.normalized_message is not None:
                            message = prepared.normalized_message
                            metadata = prepared.message_metadata
                        else:
                            message, metadata = data
                            message = normalize_lc_stream_message(message)

                        if ns_key and not is_step_card_tool_scope(ns_key=ns_key):
                            router.on_subgraph_namespace(ns_key)

                        # Filter out summarization model output, but keep UI feedback.
                        # The summarization model streams AIMessage chunks tagged
                        # with lc_source="summarization" in the callback metadata.
                        # These are hidden from the user; only the spinner and a
                        # notification widget provide feedback.
                        if prepared.is_summarization or _is_summarization_chunk(metadata):
                            if not summarization_in_progress:
                                summarization_in_progress = True
                                if adapter._set_spinner:
                                    await adapter._set_spinner(SPINNER_LABEL_OFFLOADING)
                            continue

                        # Regular (non-summarization) chunks resumed — summarization
                        # has finished. Mount the notification and reset the spinner.
                        if summarization_in_progress:
                            summarization_in_progress = False
                            try:
                                await adapter._mount_message(SummarizationMessage())
                            except Exception:
                                logger.debug(
                                    "Failed to mount summarization notification",
                                    exc_info=True,
                                )
                            if adapter._set_spinner and not _adapter_has_pending_tools(adapter):
                                await _maybe_set_thinking_spinner(
                                    adapter, clarification_pending=clarification_pending
                                )

                        if isinstance(message, HumanMessage):
                            content = message.text
                            # Flush pending text for this namespace
                            pending_text = pending_text_by_namespace.get(ns_key, "")
                            if content and pending_text:
                                await _flush_assistant_text_ns(
                                    adapter,
                                    pending_text,
                                    ns_key,
                                    assistant_message_by_namespace,
                                    router=router,
                                )
                                pending_text_by_namespace[ns_key] = ""
                            continue

                        tool_result = extract_tool_result_payload(message)
                        if tool_result is not None:
                            ev_stats.tool_results += 1
                            tool_id = tool_result.tool_call_id or None
                            if tool_id:
                                pending_tool_calls_lc.pop(str(tool_id), None)

                            record = file_op_tracker.complete_with_message(message)
                            early_untracked = False
                            if record is None:
                                result_name = str(
                                    tool_result.tool_name or getattr(message, "name", "") or ""
                                ).strip()
                                if result_name in FILE_CHANGE_TOOLS:
                                    record = handle_file_change_result_without_active_track(
                                        file_op_tracker,
                                        message,
                                        tool_name=result_name,
                                        tool_call_id=tool_id,
                                    )
                                    early_untracked = record is not None

                            sid = str(tool_id) if tool_id else ""
                            row_key = resolve_tool_result_row_key(
                                ns_key=ns_key,
                                tool_call_id=sid,
                                task_scope=router.resolve_task_scope(ns_key),
                            )
                            output_str = tool_result.output_display
                            if row_key:
                                step_w = adapter._tool_to_step.pop(row_key, None)
                                if step_w is not None:
                                    dur_ms = step_w.row_duration_ms_since_started(row_key)
                                    if not tool_result.is_error:
                                        step_w.set_tool_success(
                                            row_key, output_str, duration_ms=dur_ms
                                        )
                                    else:
                                        step_w.set_tool_error(
                                            row_key, output_str or "Error", duration_ms=dur_ms
                                        )

                            # Reshow spinner only when all in-flight tools have
                            # completed (avoids premature "Thinking..." when
                            # parallel tool calls are active).
                            if adapter._set_spinner and not _adapter_has_pending_tools(adapter):
                                await _maybe_set_thinking_spinner(
                                    adapter, clarification_pending=clarification_pending
                                )

                            # Finalize mounted file previews in place; mount completed
                            # card if needed. Early-untracked results have no widget yet
                            # and usually no diff — late arg mount finalizes instead.
                            if (
                                record
                                and record.tool_name in FILE_CHANGE_TOOLS
                                and not early_untracked
                            ):
                                pending_text = pending_text_by_namespace.get(ns_key, "")
                                if pending_text:
                                    await _flush_assistant_text_ns(
                                        adapter,
                                        pending_text,
                                        ns_key,
                                        assistant_message_by_namespace,
                                        router=router,
                                    )
                                    pending_text_by_namespace[ns_key] = ""
                                await complete_file_change_preview(
                                    adapter,
                                    record=record,
                                    assistant_id=adapter._file_preview_assistant_id,
                                )
                            continue

                        # Extract token usage (before content_blocks check — usage may
                        # be on any chunk; providers use usage_metadata or response_metadata).
                        usage = extract_stream_message_token_usage(message)
                        if usage.has_any():
                            adapter._token_event_trace.note_stream_usage(
                                input_tokens=usage.input_tokens,
                                output_tokens=usage.output_tokens,
                                total_tokens=usage.total_tokens,
                            )
                            from soothe_cli.settings import settings

                            active_model = settings.model_name or ""
                            # Always fold into turn stats first: even an orphan chunk
                            # with no step card / goal tree still updates the total.
                            turn_stats.record_request(active_model, usage)
                            if adapter._on_refresh_token_displays:
                                adapter._on_refresh_token_displays()
                            token_card = _resolve_token_target_card(
                                adapter, router, ns_key, message=message
                            )
                            if token_card is not None:
                                token_card.record_token_usage(
                                    usage.input_tokens, usage.output_tokens
                                )
                            else:
                                goal_tree = adapter._goal_tree_message
                                if goal_tree is not None:
                                    goal_tree.record_goal_token_usage(
                                        usage.input_tokens, usage.output_tokens
                                    )

                        touched_tool_ids = tool_ids_touched_by_stream_message(message)
                        if touched_tool_ids:
                            ev_stats.tool_calls += 1
                        if prepared.tool_stream_touched or touched_tool_ids:
                            last_active_tool_call_id = ingest_tool_call_stream_state(
                                pending_tool_calls_lc,
                                message,
                                is_main=(ns_key == ()),
                                last_active_id=last_active_tool_call_id,
                            )
                        if isinstance(message, (AIMessage, AIMessageChunk)) or (
                            isinstance(message, dict)
                            and (message.get("tool_call_chunks") or message.get("tool_calls"))
                        ):
                            overlay_msg = message
                            if isinstance(message, dict):
                                overlay_msg = AIMessageChunk(content="")
                            chunk_overlay = build_streaming_args_overlay(
                                overlay_msg,
                                pending_tool_calls_lc,
                                only_ids=touched_tool_ids,
                            )
                            streaming_overlay.update(chunk_overlay)
                            if ns_key:
                                alias_subgraph_pending_and_overlay(
                                    pending_tool_calls_lc,
                                    streaming_overlay,
                                    router,
                                    ns_key,
                                )
                        # Capture reasoning content from additional_kwargs for the
                        # step card Reasoning branch. Provider emits captured
                        # thinking tokens via additional_kwargs["reasoning_content"].
                        reasoning_text = ""
                        if isinstance(message, (AIMessage, AIMessageChunk)):
                            ak = getattr(message, "additional_kwargs", None) or {}
                            reasoning_text = str(ak.get("reasoning_content") or "")
                        elif isinstance(message, dict):
                            ak = message.get("additional_kwargs")
                            if isinstance(ak, dict):
                                reasoning_text = str(ak.get("reasoning_content") or "")
                        if reasoning_text:
                            # Parallel waves re-emit every step's LLM chunks under
                            # the root namespace `()`, so the namespace lookup (and
                            # every fallback below) attributes them to whichever
                            # step started last. The executor stamps the owning
                            # step id onto the metadata; consult it first.
                            step_w_reasoning = (
                                _step_card_from_message_metadata(adapter, metadata)
                                if is_step_scope
                                else None
                            )
                            if step_w_reasoning is None:
                                step_w_reasoning = adapter._step_by_namespace.get(ns_key)
                            if step_w_reasoning is None:
                                # The reasoning chunk may arrive from an execute
                                # subgraph namespace that hasn't been bound to a
                                # step card yet (binding happens on first tool call).
                                # Try resolving via the same path as token accounting,
                                # then fall back to any running step card.
                                step_w_reasoning = _resolve_token_target_card(
                                    adapter, router, ns_key, message=message
                                )
                            if step_w_reasoning is None:
                                for _sw in adapter._current_step_messages.values():
                                    if getattr(_sw, "_status", "") == "running":
                                        step_w_reasoning = _sw
                                        break
                            if step_w_reasoning is not None and hasattr(
                                step_w_reasoning, "append_reasoning_delta"
                            ):
                                step_w_reasoning.append_reasoning_delta(reasoning_text)

                        blocks = _tui_effective_ai_blocks(
                            message,
                            ns_key=ns_key,
                            streaming_overlay=streaming_overlay or None,
                        )
                        # A content-free ``goal_completion`` terminal frame still has to
                        # close the synthesis card, so it bypasses the empty-blocks gate.
                        # Reasoning-only chunks (no text blocks) should not be skipped
                        # here — they were already routed above; fall through to the
                        # empty-blocks gate which will ``continue`` naturally.
                        if not blocks and not is_goal_completion_stream_terminal(message):
                            continue

                        # ``phase=goal_completion`` → standalone ``AssistantMessage`` (all namespaces).
                        # Live ``soothe.card.*`` may also project this; prefer stream for immediate
                        # synthesis UX and skip duplicate ledger creates in ``_apply_card_wire_frame``.
                        if getattr(message, "phase", None) == "goal_completion":
                            text_gc = "\n".join(
                                str(b.get("text", ""))
                                for b in blocks
                                if isinstance(b, dict) and b.get("type") == "text"
                            )
                            is_gc_chunk = isinstance(message, AIMessageChunk)
                            is_gc_terminal = is_goal_completion_stream_terminal(message)
                            if text_gc == "" and is_gc_chunk and not is_gc_terminal:
                                continue

                            output_text = text_gc
                            if (
                                is_main_agent
                                and _tui_goal_completion_matches_prior_main_visible_answer(
                                    adapter,
                                    ns_key=ns_key,
                                    output_text=output_text,
                                    pending_execute_text=pending_text_by_namespace.get(ns_key, ""),
                                )
                            ):
                                if adapter._set_active_message:
                                    adapter._set_active_message(None)
                                await _sync_goal_completion_thinking_row_time(
                                    adapter,
                                    goal_loop_start_monotonic=goal_loop_start_monotonic,
                                    turn_start_monotonic=start_time,
                                    clarification_pending=clarification_pending,
                                )
                                continue

                            ev_stats.text_chunks += 1
                            pending_text = pending_text_by_namespace.get(ns_key, "")
                            existing_msg = assistant_message_by_namespace.get(ns_key)
                            stream_msg = goal_completion_stream_by_namespace.get(ns_key)
                            in_gc_stream = is_gc_chunk or stream_msg is not None

                            if in_gc_stream:
                                if pending_text:
                                    await _flush_assistant_text_ns(
                                        adapter,
                                        pending_text,
                                        ns_key,
                                        assistant_message_by_namespace,
                                        router=router,
                                    )
                                    pending_text_by_namespace[ns_key] = ""
                                    assistant_message_by_namespace.pop(ns_key, None)

                                if stream_msg is None:
                                    # A terminal frame after the card was already closed
                                    # (loop completion beat it, or the daemon re-stamped
                                    # the last block) must not mount a second report.
                                    if is_gc_terminal and (
                                        not output_text
                                        or adapter._goal_completion_mounted_this_turn
                                    ):
                                        await _sync_goal_completion_thinking_row_time(
                                            adapter,
                                            goal_loop_start_monotonic=goal_loop_start_monotonic,
                                            turn_start_monotonic=start_time,
                                            clarification_pending=clarification_pending,
                                        )
                                        continue
                                    if adapter._set_spinner:
                                        await adapter._set_spinner(SPINNER_LABEL_SYNTHESIZING)
                                    msg_id = f"asst-{uuid.uuid4().hex[:8]}"
                                    if adapter._set_active_message:
                                        adapter._set_active_message(msg_id)
                                    stream_msg = AssistantMessage(id=msg_id, variant=REPORT_VARIANT)
                                    await adapter._mount_message(stream_msg)
                                    goal_completion_stream_by_namespace[ns_key] = stream_msg

                                if output_text and output_text not in getattr(
                                    stream_msg, "_content", ""
                                ):
                                    await stream_msg.append_content(output_text)
                                if is_gc_terminal or not is_gc_chunk:
                                    await _finalize_goal_completion_stream(
                                        adapter,
                                        stream_msg,
                                        ns_key=ns_key,
                                        goal_completion_stream_by_namespace=goal_completion_stream_by_namespace,
                                        assistant_message_by_namespace=assistant_message_by_namespace,
                                        extra_text="",
                                        goal_loop_start_monotonic=goal_loop_start_monotonic,
                                        turn_start_monotonic=start_time,
                                    )
                                continue

                            if existing_msg is not None:
                                if adapter._set_active_message:
                                    adapter._set_active_message(None)
                                await _maybe_set_thinking_spinner(
                                    adapter, clarification_pending=clarification_pending
                                )
                                continue

                            if pending_text:
                                await _flush_assistant_text_ns(
                                    adapter,
                                    pending_text,
                                    ns_key,
                                    assistant_message_by_namespace,
                                    router=router,
                                )
                                pending_text_by_namespace[ns_key] = ""
                                assistant_message_by_namespace.pop(ns_key, None)

                            repaired_output = RendererBase.repair_concatenated_output(output_text)
                            output_widget = AssistantMessage(
                                repaired_output,
                                id=f"asst-{uuid.uuid4().hex[:8]}",
                                variant=REPORT_VARIANT,
                            )
                            await adapter._mount_message(output_widget)
                            await output_widget.write_initial_content()
                            adapter._goal_completion_mounted_this_turn = True
                            if adapter._sync_message_content and output_widget.id:
                                adapter._sync_message_content(
                                    output_widget.id,
                                    repaired_output,
                                )
                            assistant_message_by_namespace[ns_key] = output_widget

                            if adapter._set_active_message:
                                adapter._set_active_message(None)
                            await _sync_goal_completion_thinking_row_time(
                                adapter,
                                goal_loop_start_monotonic=goal_loop_start_monotonic,
                                turn_start_monotonic=start_time,
                                clarification_pending=clarification_pending,
                            )
                            continue

                        if await _try_mount_instant_loop_assistant_phase(
                            adapter,
                            message=message,
                            blocks=blocks,
                            ns_key=ns_key,
                            is_main_agent=is_main_agent,
                            suppress_main_agent_assistant_text=suppress_main_agent_assistant_text,
                            pending_text_by_namespace=pending_text_by_namespace,
                            assistant_message_by_namespace=assistant_message_by_namespace,
                            router=router,
                            ev_stats=ev_stats,
                            clarification_pending=clarification_pending,
                        ):
                            continue

                        for block in blocks:
                            block_type = block.get("type")

                            if block_type == "text":
                                if suppress_main_agent_assistant_text:
                                    continue
                                task_scope_txt = (
                                    router.resolve_task_scope(ns_key) if ns_key else None
                                )
                                phase_loop = getattr(message, "phase", None)
                                text = block.get("text", "") or ""
                                if task_scope_txt is not None:
                                    if (
                                        phase_loop
                                        in (
                                            "execute_step",
                                            "execute_wave",
                                        )
                                        and text.strip()
                                    ):
                                        tcid = str(task_scope_txt[0] or "").strip()
                                        if tcid:
                                            parent_tool = router.resolve_parent(
                                                task_scope_txt,
                                                step_cards=adapter._current_step_messages,
                                                tool_display_by_call_id=adapter._tool_display_by_call_id,
                                            )
                                            if parent_tool is not None and hasattr(
                                                parent_tool, "set_result_preview"
                                            ):
                                                prev = task_loop_assistant_by_tcid.get(tcid, "")
                                                task_loop_assistant_by_tcid[tcid] = prev + text
                                                parent_tool.set_result_preview(
                                                    task_loop_assistant_by_tcid[tcid]
                                                )
                                    continue
                                # Step reasoning: the CoreAgent (deepagents) reply
                                # emitted after a tool call arrives untagged (no
                                # ``phase``), so it matches no user-visible loop
                                # output phase and would be dropped by the gates
                                # below. Surface it on the step card's Reasoning
                                # branch instead of letting it vanish. Checked
                                # before subgraph suppression because step-scope
                                # execute namespaces are also step-owned text.
                                if _is_step_reasoning_candidate(
                                    is_step_scope=is_step_scope,
                                    text=text,
                                    reasoning_text=reasoning_text,
                                    message=message,
                                    phase_loop=phase_loop,
                                ):
                                    step_w_reasoning = _resolve_step_card_for_scoped_text(
                                        adapter, router, ns_key, message, metadata
                                    )
                                    if step_w_reasoning is not None and hasattr(
                                        step_w_reasoning, "append_reasoning_delta"
                                    ):
                                        step_w_reasoning.append_reasoning_delta(text)
                                        continue
                                if suppress_subgraph_assistant_text:
                                    continue
                                if not text:
                                    continue
                                if phase_loop == "execute_step" and is_main_agent and text.strip():
                                    step_w = (
                                        _step_card_from_message_metadata(adapter, metadata)
                                        if is_step_scope
                                        else None
                                    )
                                    if step_w is None:
                                        step_w = adapter._step_by_namespace.get(ns_key)
                                    if step_w is not None:
                                        step_w.append_execute_assistant_delta(text)
                                    # Never mount standalone assistant cards for execute-step prose
                                    # (aggregated on the step card when present).
                                    continue

                                # Main graph: skip standalone AssistantMessage for intermediate
                                # streams (execute_wave, unphased, etc.). RFC-614 user-output
                                # phases (goal_interrupted, intent hints, …) still stream here;
                                # goal_completion / chitchat / plan_direct / autonomous_goal are
                                # handled above via dedicated / instant mounts.
                                if (
                                    is_main_agent
                                    and assistant_output_phase(message)
                                    not in LOOP_ASSISTANT_OUTPUT_PHASES
                                ):
                                    continue

                                # Track accumulated text for reference
                                pending_text = pending_text_by_namespace.get(ns_key, "")
                                pending_text += text
                                pending_text_by_namespace[ns_key] = pending_text

                                # Get or create assistant message for this namespace
                                current_msg = assistant_message_by_namespace.get(ns_key)
                                ev_stats.text_chunks += 1
                                if current_msg is None:
                                    if adapter._set_spinner:
                                        await adapter._set_spinner(SPINNER_LABEL_WRITING)
                                    msg_id = f"asst-{uuid.uuid4().hex[:8]}"
                                    # Mark active BEFORE mounting so pruning
                                    # (triggered by mount) won't remove it
                                    # (_mount_message can trigger
                                    # _prune_old_messages if the window exceeds
                                    # WINDOW_SIZE.)
                                    if adapter._set_active_message:
                                        adapter._set_active_message(msg_id)
                                    current_msg = AssistantMessage(id=msg_id)
                                    await adapter._mount_message(current_msg)
                                    assistant_message_by_namespace[ns_key] = current_msg

                                # Append just the new text chunk for smoother
                                # streaming (batched plain-text updates on the card)
                                await current_msg.append_content(text)

                            elif block_type in {"tool_call_chunk", "tool_call", "tool_use"}:
                                chunk_name = block.get("name")
                                chunk_args = block.get("args")
                                if chunk_args is None and block_type == "tool_use":
                                    chunk_args = block.get("input")
                                chunk_id = block.get("id")
                                chunk_index = block.get("index")

                                buffer_key: str | int
                                if chunk_index is not None:
                                    buffer_key = chunk_index
                                elif chunk_id is not None:
                                    buffer_key = chunk_id
                                else:
                                    buffer_key = f"unknown-{len(tool_call_buffers)}"

                                buffer = tool_call_buffers.setdefault(
                                    buffer_key,
                                    {
                                        "name": None,
                                        "id": None,
                                        "args": None,
                                        "args_parts": [],
                                    },
                                )

                                if chunk_name:
                                    buffer["name"] = chunk_name
                                if chunk_id:
                                    buffer["id"] = chunk_id

                                if isinstance(chunk_args, dict):
                                    buffer["args"] = chunk_args
                                    buffer["args_parts"] = []
                                elif isinstance(chunk_args, str):
                                    if chunk_args:
                                        parts: list[str] = buffer.setdefault("args_parts", [])
                                        if not parts or chunk_args != parts[-1]:
                                            parts.append(chunk_args)
                                        buffer["args"] = "".join(parts)
                                elif chunk_args is not None:
                                    buffer["args"] = chunk_args

                                buffer_name = buffer.get("name")
                                buffer_id = buffer.get("id")
                                if buffer_name is None:
                                    continue

                                lookup_id = str(buffer_id) if buffer_id is not None else ""
                                if not lookup_id and is_step_scope and buffer_name:
                                    bound_step_id = ""
                                    if len(router.active_step_ids) == 1:
                                        bound_step_id = next(iter(router.active_step_ids))
                                    elif adapter._step_by_namespace.get(ns_key) is not None:
                                        bound_step_id = getattr(
                                            adapter._step_by_namespace[ns_key],
                                            "_step_id",
                                            "",
                                        )
                                    if bound_step_id:
                                        lookup_id = predict_main_execute_tool_call_id(
                                            bound_step_id,
                                            tool_call_id=lookup_id,
                                            tool_name=str(buffer_name),
                                            chunk_index=chunk_index,
                                        )
                                raw_args_stream = ""
                                pend_stream = (
                                    pending_tool_calls_lc.get(lookup_id) if lookup_id else None
                                )
                                if isinstance(pend_stream, dict):
                                    raw_args_stream = str(pend_stream.get("args_str", ""))

                                parsed_args: dict[str, Any] = {}
                                args_still_streaming = False
                                raw_args_field = buffer.get("args")
                                if isinstance(raw_args_field, str):
                                    if not raw_args_field.strip():
                                        args_still_streaming = True
                                    else:
                                        try:
                                            loaded = json.loads(raw_args_field)
                                            parsed_args = (
                                                loaded
                                                if isinstance(loaded, dict)
                                                else {"value": loaded}
                                            )
                                        except json.JSONDecodeError:
                                            args_still_streaming = True
                                            parsed_args = {}
                                elif raw_args_field is None:
                                    args_still_streaming = True
                                elif isinstance(raw_args_field, dict):
                                    parsed_args = raw_args_field
                                else:
                                    parsed_args = {"value": raw_args_field}

                                if isinstance(parsed_args, dict):
                                    parsed_args = extract_tool_args_dict(parsed_args)

                                merge_lookup_id = lookup_id
                                if lookup_id and not is_step_scope:
                                    ts_merge = router.resolve_task_scope(ns_key)
                                    merge_lookup_id, _rk = canonical_subgraph_tool_ids(
                                        ns_key, str(lookup_id), task_scope=ts_merge
                                    )
                                    merge_lookup_id = merge_lookup_id or lookup_id
                                if merge_lookup_id:
                                    parsed_args = merge_tool_display_args(
                                        merge_lookup_id,
                                        block_args=parsed_args,
                                        streaming_overlay=streaming_overlay,
                                        pending_tool_calls_lc=pending_tool_calls_lc,
                                        message=message,
                                        tool_name=buffer_name,
                                    )
                                    resolved_tool_name = resolve_stream_tool_name(
                                        lookup_id,
                                        chunk_name=buffer_name,
                                        pending_tool_calls_lc=pending_tool_calls_lc,
                                    )
                                    if resolved_tool_name:
                                        buffer_name = resolved_tool_name
                                        buffer["name"] = resolved_tool_name

                                if tool_args_meaningful(parsed_args):
                                    args_still_streaming = False

                                args_meaningful = tool_args_meaningful(parsed_args)
                                ingest_for_stats = should_ingest_tool_for_step_stats(
                                    is_step_card_scope=is_step_scope,
                                    tool_name=str(buffer_name or ""),
                                    tool_call_id=str(lookup_id or ""),
                                    args_meaningful=args_meaningful,
                                )

                                if args_still_streaming and not ingest_for_stats:
                                    continue

                                # Flush pending text before a meaningful tool call.
                                pending_text = pending_text_by_namespace.get(ns_key, "")
                                if pending_text:
                                    await _flush_assistant_text_ns(
                                        adapter,
                                        pending_text,
                                        ns_key,
                                        assistant_message_by_namespace,
                                        router=router,
                                    )
                                    pending_text_by_namespace[ns_key] = ""
                                    assistant_message_by_namespace.pop(ns_key, None)

                                if lookup_id and buffer_name and ingest_for_stats:
                                    if buffer_name in FILE_CHANGE_TOOLS and args_meaningful:
                                        file_tcid = str(lookup_id)
                                        if not is_step_scope:
                                            ts_file = router.resolve_task_scope(ns_key)
                                            file_tcid, _fk = canonical_subgraph_tool_ids(
                                                ns_key, file_tcid, task_scope=ts_file
                                            )
                                            file_tcid = file_tcid or str(lookup_id)
                                        track_file_operation(
                                            file_op_tracker,
                                            buffer_name,
                                            parsed_args,
                                            file_tcid,
                                        )
                                        await mount_file_change_preview(
                                            adapter,
                                            tool_name=buffer_name,
                                            args=parsed_args,
                                            tool_call_id=file_tcid,
                                            assistant_id=assistant_id,
                                            file_op_tracker=file_op_tracker,
                                        )

                                    if is_step_scope and buffer_name == "task":
                                        if not is_inner_subgraph_task_tool_id(str(lookup_id)):
                                            parsed_step_id, _, _, _ = parse_unified_tool_call_id(
                                                str(lookup_id)
                                            )
                                            bound_step_id = parsed_step_id or (
                                                router.step_id_for_tool(str(lookup_id))
                                            )
                                            _ingest_main_task_tool_on_step_card(
                                                adapter,
                                                router,
                                                str(lookup_id),
                                                parsed_args,
                                                bound_step_id=bound_step_id,
                                            )
                                    elif is_step_scope and buffer_name != "task":
                                        parsed_sid, _, _, _ = parse_unified_tool_call_id(
                                            str(lookup_id)
                                        )
                                        bound_step_id = parsed_sid or router.step_id_for_tool(
                                            str(lookup_id)
                                        )
                                        active_step = _resolve_step_widget_for_tool(
                                            adapter,
                                            router,
                                            bound_step_id=bound_step_id,
                                            ns_key=ns_key,
                                        )
                                        if active_step is not None:
                                            # Bind the execute namespace to this step card
                                            # so token-usage chunks resolve correctly
                                            # during parallel waves.
                                            _register_execute_namespace_binding(
                                                adapter,
                                                router,
                                                ns_key,
                                                step_id=str(
                                                    getattr(active_step, "_step_id", "")
                                                    or bound_step_id
                                                ),
                                            )
                                            if active_step.has_tool_call_row(lookup_id):
                                                if not ui_coalesce.should_skip_messages_arg_refresh(
                                                    str(lookup_id)
                                                ):
                                                    active_step.update_tool_args(
                                                        lookup_id, parsed_args
                                                    )
                                            else:
                                                _register_main_tool_on_step_card(
                                                    adapter,
                                                    router,
                                                    active_step,
                                                    str(lookup_id),
                                                    buffer_name,
                                                    parsed_args,
                                                    raw_args=raw_args_stream,
                                                )
                                                await _maybe_set_running_tools_spinner(
                                                    adapter,
                                                    clarification_pending=clarification_pending,
                                                )
                                        else:
                                            orphan = _orphan_card_for_tool_call(
                                                adapter,
                                                tool_call_id=str(lookup_id),
                                                step_id=bound_step_id,
                                            )
                                            if orphan is not None:
                                                _ingest_tool_on_display_card(
                                                    adapter,
                                                    orphan,
                                                    display_key=str(lookup_id),
                                                    tool_name=buffer_name,
                                                    args=parsed_args,
                                                    raw_args=raw_args_stream,
                                                )
                                                await _maybe_set_running_tools_spinner(
                                                    adapter,
                                                    clarification_pending=clarification_pending,
                                                )
                                            else:
                                                router.buffer_main_tool(
                                                    str(lookup_id),
                                                    buffer_name,
                                                    parsed_args,
                                                    raw_args=raw_args_stream,
                                                )
                                    elif not is_step_scope:
                                        ts_disp = router.resolve_task_scope(ns_key)
                                        _merge_disp, display_key = canonical_subgraph_tool_ids(
                                            ns_key, str(lookup_id), task_scope=ts_disp
                                        )
                                        display_key = display_key or str(lookup_id)
                                        _route_subgraph_tool_call(
                                            adapter,
                                            router,
                                            ns_key=ns_key,
                                            lookup_id=str(lookup_id),
                                            display_key=display_key,
                                            tool_name=buffer_name,
                                            args=parsed_args,
                                            raw_args=raw_args_stream,
                                        )
                                        await _maybe_set_running_tools_spinner(
                                            adapter,
                                            clarification_pending=clarification_pending,
                                        )

                                tool_call_buffers.pop(buffer_key, None)

                        if is_stream_terminal(message):
                            pending_text = pending_text_by_namespace.get(ns_key, "")
                            retain_ns = _retain_assistant_ns_on_stream_terminal(
                                message,
                                ns_key=ns_key,
                                assistant_message_by_namespace=assistant_message_by_namespace,
                                is_main_agent=is_main_agent,
                            )
                            if pending_text:
                                await _flush_assistant_text_ns(
                                    adapter,
                                    pending_text,
                                    ns_key,
                                    assistant_message_by_namespace,
                                    router=router,
                                )
                                pending_text_by_namespace[ns_key] = ""
                            elif retain_ns:
                                current_msg = assistant_message_by_namespace.get(ns_key)
                                if current_msg is not None:
                                    await current_msg.stop_stream()
                                    if adapter._sync_message_content and current_msg.id:
                                        adapter._sync_message_content(
                                            current_msg.id,
                                            current_msg._content,
                                        )
                            if not retain_ns:
                                assistant_message_by_namespace.pop(ns_key, None)

                    elif current_stream_mode == "custom":
                        if isinstance(data, dict):
                            event_type = str(data.get("type", ""))
                            if event_type in (STEP_HEARTBEAT_EVENT, STEP_DISPATCH_RETRY_EVENT):
                                if summarization_in_progress:
                                    await _replace_stale_offloading_spinner(
                                        adapter,
                                        event_type=event_type,
                                        data=data,
                                        goal_loop_start_monotonic=goal_loop_start_monotonic,
                                        turn_start_monotonic=start_time,
                                        clarification_pending=clarification_pending,
                                    )
                                continue
                            apply_card = adapter._apply_card_wire_frame
                            if callable(apply_card) and await apply_card(data):
                                continue
                            if event_type == TOOL_CALL_UPDATES_BATCH:
                                updates = data.get("updates")
                                if isinstance(updates, list):
                                    for upd in updates:
                                        if isinstance(upd, dict):
                                            await apply_tool_call_wire_update(
                                                adapter,
                                                router,
                                                data=upd,
                                                ns_key=ns_key,
                                                pending_tool_calls_lc=pending_tool_calls_lc,
                                                streaming_overlay=streaming_overlay,
                                                ui_coalesce=ui_coalesce,
                                                file_op_tracker=file_op_tracker,
                                            )
                                continue
                            if await apply_tool_call_wire_update(
                                adapter,
                                router,
                                data=data,
                                ns_key=ns_key,
                                pending_tool_calls_lc=pending_tool_calls_lc,
                                streaming_overlay=streaming_overlay,
                                ui_coalesce=ui_coalesce,
                                file_op_tracker=file_op_tracker,
                            ):
                                continue
                            if event_type.startswith("soothe.error"):
                                error_text = str(
                                    data.get("error") or data.get("message") or "Agent error"
                                )
                                adapter.finalize_pending_tools_with_error(error_text)
                                adapter.finalize_pending_steps_with_error(error_text)
                                await adapter._mount_message(AppMessage(error_text))
                                if adapter._set_spinner:
                                    await adapter._set_spinner(None)
                                continue

                            if event_type == STRANGE_LOOP_STARTED:
                                if not ns_key:
                                    goal_loop_start_monotonic = time.monotonic()
                                    # The exec goal started — clear the plan-approve
                                    # follow-on flag so the spinner no longer treats
                                    # this as a submit gap.
                                    adapter._plan_approve_follow_on_pending = False
                                    if adapter._set_spinner:
                                        await adapter._set_spinner(
                                            SPINNER_LABEL_THINKING,
                                            turn_start_mono=goal_loop_start_monotonic,
                                            reset_turn_start_only=True,
                                        )
                                    ui_coalesce.execute_wave_active = True
                                    adapter._last_completed_main_step_execute_prose = ""
                                    adapter._last_main_flushed_assistant_prose = ""
                                    goal = str(data.get("goal", "")).strip()
                                    await _ensure_goal_tree_message(adapter, goal=goal)
                                pending_text = pending_text_by_namespace.get(ns_key, "")
                                if pending_text:
                                    await _flush_assistant_text_ns(
                                        adapter,
                                        pending_text,
                                        ns_key,
                                        assistant_message_by_namespace,
                                        router=router,
                                    )
                                    pending_text_by_namespace[ns_key] = ""
                                    assistant_message_by_namespace.pop(ns_key, None)
                                continue

                            if event_type == STREAM_END:
                                scope = str(data.get("scope", ""))
                                # Cancel flags come from DaemonSession when STREAM_END is
                                # observed on the wire; do not re-parse reasons here.
                                if (
                                    scope == "turn"
                                    or str(data.get("phase", "")) == "goal_completion"
                                ):
                                    await _finalize_goal_completion_streams(
                                        adapter,
                                        goal_completion_stream_by_namespace=goal_completion_stream_by_namespace,
                                        assistant_message_by_namespace=assistant_message_by_namespace,
                                        goal_loop_start_monotonic=goal_loop_start_monotonic,
                                        turn_start_monotonic=start_time,
                                    )
                                continue

                            if event_type == STRANGE_LOOP_COMPLETED:
                                # Turn-end authoritative total reconciles the live
                                # counter before the turn baseline is committed.
                                _apply_backend_loop_tokens_event(
                                    adapter,
                                    data,
                                    source="completed",
                                )
                                if not ns_key:
                                    # Loop completion is the last frame most clients
                                    # observe: the turn ends here and the drain window
                                    # usually closes before ``scope=turn`` arrives. Close
                                    # any synthesis card now rather than leaving it
                                    # streaming plain text with a running dot.
                                    await _finalize_goal_completion_streams(
                                        adapter,
                                        goal_completion_stream_by_namespace=goal_completion_stream_by_namespace,
                                        assistant_message_by_namespace=assistant_message_by_namespace,
                                        goal_loop_start_monotonic=goal_loop_start_monotonic,
                                        turn_start_monotonic=start_time,
                                    )
                                    # Root goal terminal: the loop graph is no
                                    # longer paused, so any clarification /
                                    # tool-approval card left unsubmitted by an
                                    # earlier suspended goal (answered as a new
                                    # goal, cancelled, or consumed server-side)
                                    # is stale. Release it or
                                    # ``_queue_drain_blocked()`` latches and
                                    # locally queued goals never drain.
                                    if await _release_stale_clarification_state(adapter):
                                        clarification_pending = False
                                    follow_on = (
                                        data.get("follow_on") if isinstance(data, dict) else None
                                    )
                                    # Park user-confirmed handoffs for the
                                    # follow-up bar; auto handoffs (plan
                                    # approve) execute without the bar.
                                    adapter._pending_follow_on = (
                                        dict(follow_on)
                                        if isinstance(follow_on, dict)
                                        and follow_on.get("confirmation") == "user"
                                        else None
                                    )
                                    auto_handoff = _is_auto_follow_on(follow_on)
                                    # Terminal footer: an auto handoff enqueues
                                    # its exec goal immediately, so the
                                    # successor turn re-anchors the goal tree
                                    # and a "Done" footer here would flash
                                    # misleadingly. A user-confirmed handoff
                                    # parks instead — the goal itself finished,
                                    # so the footer renders with a muted
                                    # "answered — execution pending" label
                                    # (the follow-up bar is the pending
                                    # action) and the stream-end safety net
                                    # sees a terminal tree instead of marking
                                    # the goal interrupted.
                                    if adapter._goal_tree_message is not None and not auto_handoff:
                                        footer_status = (
                                            "answered — execution pending"
                                            if adapter._pending_follow_on
                                            else str(data.get("status", "done"))
                                        )
                                        goal_elapsed_start = _goal_loop_elapsed_start(
                                            goal_loop_start_monotonic=goal_loop_start_monotonic,
                                            turn_start_monotonic=start_time,
                                        )
                                        goal_duration_ms = (
                                            max(
                                                0,
                                                int((time.monotonic() - goal_elapsed_start) * 1000),
                                            )
                                            if goal_elapsed_start is not None
                                            else None
                                        )
                                        adapter._goal_tree_message.set_loop_finished(
                                            status=footer_status,
                                            goal_progress=str(data.get("goal_progress", "")),
                                            completion_summary=str(
                                                data.get("completion_summary", "")
                                                or data.get("evidence_summary", "")
                                                or ""
                                            ),
                                            total_steps=int(data.get("total_steps", 0) or 0),
                                            duration_ms=goal_duration_ms,
                                        )
                                    if not goal_completed_logged:
                                        _log_goal_completed_event_stats(
                                            ev_stats,
                                            turn_stats,
                                            daemon_session,
                                            status=str(data.get("status", "done")),
                                            goal_progress=str(data.get("goal_progress", "")),
                                            total_steps=int(data.get("total_steps", 0) or 0),
                                            elapsed_seconds=time.monotonic() - start_time,
                                        )
                                        goal_completed_logged = True
                                    # Loop is done even if the WS turn stream is slow to
                                    # close — do not leave the thinking row spinning.
                                    # Exception: an auto handoff (plan approve) means
                                    # the daemon is about to enqueue the exec goal.
                                    # Keep the "Submitting" spinner alive so the thinking
                                    # row stays active through the plan→exec transition;
                                    # the exec goal's ``STRANGE_LOOP_STARTED`` will
                                    # re-anchor and replace it. A user-confirmed handoff
                                    # parks instead — nothing is enqueued, so the
                                    # spinner must drop and the follow-up bar carries
                                    # the turn's terminal state.
                                    if adapter._set_spinner and not clarification_pending:
                                        if auto_handoff:
                                            adapter._plan_approve_follow_on_pending = True
                                            await adapter._set_spinner(SPINNER_LABEL_SUBMITTING)
                                        else:
                                            await adapter._set_spinner(None)
                                continue

                            if event_type in (
                                LOOP_CLARIFICATION_REQUESTED,
                                LOOP_CLARIFICATION_DEFERRED,
                            ):
                                origin_node = str(data.get("origin_node") or "")
                                plan_path = str(data.get("plan_path") or "")
                                plan_markdown = str(data.get("plan_markdown") or "")
                                # Defense: skip empty plan-review remounts
                                # (resume re-emit with fresh scratch / no plan body).
                                if (
                                    event_type == LOOP_CLARIFICATION_REQUESTED
                                    and origin_node == "plan_mode_review"
                                    and not plan_path.strip()
                                    and not plan_markdown.strip()
                                ):
                                    continue
                                clarification_pending = True
                                # Persist on the adapter so the next ``send_turn``
                                # attaches ``clarification_answer=True`` and the
                                # input UI can hint at it.
                                adapter._clarification_pending = True
                                if event_type == LOOP_CLARIFICATION_REQUESTED:
                                    raw_questions = data.get("questions") or []
                                    # Preserve structured dicts for all origins
                                    # (HITL origins now emit QuestionSpec dicts too).
                                    questions_list = [
                                        q
                                        for q in raw_questions
                                        if (
                                            q.get("question", "").strip()
                                            if isinstance(q, dict)
                                            else str(q).strip()
                                        )
                                    ]
                                    if questions_list and _should_show_clarification_prompt(
                                        event_data=data,
                                        fallback_mode=clarification_mode,
                                    ):
                                        await _mount_manual_clarification_input(
                                            adapter,
                                            questions=questions_list,
                                            origin_node=origin_node,
                                            plan_path=plan_path,
                                            plan_markdown=plan_markdown,
                                            step_id=str(data.get("step_id") or ""),
                                            auto_answer=_auto_answer_of(data),
                                            auto_confidence=_auto_confidence_of(data),
                                            confirm_timeout_s=_confirm_timeout_of(data),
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
                                continue

                            if event_type == LOOP_CLARIFICATION_ANSWERED:
                                clarification_pending = False
                                adapter._clarification_pending = False
                                # IG-SLP-017: an answer applied without this
                                # card's own submission (e.g. the confirm
                                # window disabled) closes any still-open card
                                # from the answers carried on the event.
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
                                # Evict already-submitted clarification cards so a
                                # later approval for a different step is not
                                # deduped against this answered one (the loop
                                # would otherwise park in await_clarification
                                # with no visible prompt).
                                adapter._clarification_input_by_step = {
                                    _k: _w
                                    for _k, _w in adapter._clarification_input_by_step.items()
                                    if not getattr(_w, "_submitted", False)
                                }
                                if adapter._resume_spinner:
                                    await adapter._resume_spinner()
                                continue

                            if event_type == STRANGE_LOOP_PLAN_DECISION and not ns_key:
                                raw_steps = data.get("steps")
                                if isinstance(raw_steps, list):
                                    execution_mode = str(data.get("execution_mode", "")).strip()
                                    adapter._last_plan_execution_mode = execution_mode or None
                                    task_complexity = str(data.get("task_complexity") or "").strip()
                                    _record_plan_step_dag(adapter, raw_steps)
                                    adapter._execute_wave_total = len(raw_steps)
                                    done_steps = int(data.get("done_steps", 0) or 0)
                                    adapter._execute_wave_completed = min(
                                        done_steps,
                                        len(raw_steps),
                                    )
                                    await cleanup_stale_plan_step_cards(
                                        adapter,
                                        steps=raw_steps,
                                    )
                                    if adapter._goal_tree_message is None:
                                        await _ensure_goal_tree_message(adapter)
                                    tree = adapter._goal_tree_message
                                    if tree is not None:
                                        tree.sync_plan_steps(raw_steps)
                                        if task_complexity:
                                            tree.set_task_complexity(task_complexity)
                                    if execution_mode == "parallel":
                                        ui_coalesce.execute_wave_active = True
                                continue

                            if event_type == STRANGE_LOOP_STEP_QUEUED:
                                step_id = str(data.get("step_id", "")).strip()
                                description = str(data.get("description", "")).strip()
                                if step_id and not ns_key:
                                    _sync_goal_tree_step_phase(
                                        adapter,
                                        step_id,
                                        "queued",
                                        description=description,
                                    )
                                continue

                            if event_type == STRANGE_LOOP_STEP_STARTED:
                                ui_coalesce.execute_wave_active = True
                                step_id = str(data.get("step_id", "")).strip()
                                description = str(data.get("description", "")).strip()
                                logger.debug(
                                    "[STEP_STARTED] received step_id=%s ns=%r",
                                    step_id,
                                    ns_key,
                                )
                                if step_id:
                                    pending_text = pending_text_by_namespace.get(ns_key, "")
                                    if pending_text:
                                        await _flush_assistant_text_ns(
                                            adapter,
                                            pending_text,
                                            ns_key,
                                            assistant_message_by_namespace,
                                            router=router,
                                        )
                                        pending_text_by_namespace[ns_key] = ""
                                        assistant_message_by_namespace.pop(ns_key, None)
                                    _finalize_stuck_dependency_predecessors(
                                        adapter,
                                        router,
                                        next_step_id=step_id,
                                        ns_key=ns_key,
                                    )
                                    _, step_widget = _lookup_step_card(adapter, step_id)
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
                                    context_pct = data.get("context_percentage_consumed")
                                    if isinstance(context_pct, (int, float)) and context_pct > 0:
                                        step_widget.set_context_pct(float(context_pct))
                                    if not ns_key:
                                        _sync_goal_tree_step_phase(
                                            adapter,
                                            step_id,
                                            "running",
                                            description=description,
                                        )
                                    adapter._step_by_namespace[ns_key] = step_widget
                                    router.on_step_started(step_id)
                                    if adapter._set_spinner and not clarification_pending:
                                        await adapter._set_spinner(
                                            SPINNER_LABEL_EXECUTING,
                                            hint_extra=_execute_progress_hint(adapter),
                                        )
                                    logger.debug(
                                        "[STEP_STARTED] step_card step_id=%s ns=%r",
                                        step_id,
                                        ns_key,
                                    )
                                    router.route_pending_main_tools(
                                        adapter._current_step_messages,
                                        adapter._tool_to_step,
                                        adapter._tool_display_by_call_id,
                                    )
                                    router.route_pending_subgraph_tools(
                                        adapter._current_step_messages,
                                        adapter._tool_to_step,
                                        adapter._tool_display_by_call_id,
                                    )

                                    continue

                            if event_type == STRANGE_LOOP_STEP_COMPLETED:
                                step_id = str(data.get("step_id", "")).strip()
                                _apply_backend_loop_tokens_event(
                                    adapter,
                                    data,
                                    source="step_completed",
                                    step_id=step_id,
                                )
                                if step_id:
                                    # Drain buffered tools that still reference this
                                    # step (or its sibling parallel steps) while
                                    # the widget is reachable via
                                    # ``_current_step_messages`` and
                                    # ``active_step_ids`` still includes
                                    # in-flight siblings. Running this BEFORE
                                    # ``on_step_completed`` prevents the
                                    # single-active-step fallback in
                                    # ``route_pending_main_tools`` from
                                    # misrouting non-unified tools to the only
                                    # remaining sibling.
                                    router.route_pending_main_tools(
                                        adapter._current_step_messages,
                                        adapter._tool_to_step,
                                        adapter._tool_display_by_call_id,
                                    )
                                    router.route_pending_subgraph_tools(
                                        adapter._current_step_messages,
                                        adapter._tool_to_step,
                                        adapter._tool_display_by_call_id,
                                    )
                                    router.on_step_completed(step_id)
                                    if adapter._execute_wave_total > 0:
                                        adapter._execute_wave_completed = min(
                                            adapter._execute_wave_completed + 1,
                                            adapter._execute_wave_total,
                                        )
                                    pending_text = pending_text_by_namespace.get(ns_key, "")
                                    if pending_text:
                                        await _flush_assistant_text_ns(
                                            adapter,
                                            pending_text,
                                            ns_key,
                                            assistant_message_by_namespace,
                                            router=router,
                                        )
                                        pending_text_by_namespace[ns_key] = ""
                                        assistant_message_by_namespace.pop(ns_key, None)
                                    success = bool(data.get("success", True))
                                    duration_ms = int(data.get("duration_ms", 0))
                                    tool_call_count = int(data.get("tool_call_count", 0))
                                    summary = str(
                                        data.get("summary", "")
                                        or data.get("output_preview", "")
                                        or ""
                                    )
                                    if not summary.strip():
                                        summary = "Failed" if not success else "Done"
                                    _finalize_task_rows_for_step(
                                        adapter,
                                        step_id,
                                        success=success,
                                    )
                                    widget = _pop_step_card_from_adapter(adapter, step_id)
                                    if widget is None:
                                        logger.warning(
                                            "step.completed for %s but no tracked step card found",
                                            step_id,
                                        )
                                    if widget is not None:
                                        if adapter._step_by_namespace.get(ns_key) is widget:
                                            adapter._step_by_namespace.pop(ns_key, None)
                                        stale_tool_ids = [
                                            k
                                            for k, sw in adapter._tool_to_step.items()
                                            if sw is widget
                                        ]
                                        for k in stale_tool_ids:
                                            adapter._tool_to_step.pop(k, None)
                                        for k, parent in list(
                                            adapter._tool_display_by_call_id.items()
                                        ):
                                            if parent is widget:
                                                adapter._tool_display_by_call_id.pop(k, None)
                                        # Log step completion with tool stats details
                                        _log_step_completion_stats(
                                            logger,
                                            step_id,
                                            widget,
                                            success,
                                            duration_ms,
                                            tool_call_count,
                                        )
                                        widget.set_complete(
                                            success,
                                            duration_ms,
                                            tool_call_count,
                                            summary,
                                        )
                                        if not ns_key and adapter._goal_tree_message is not None:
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
                                                confidence=(
                                                    float(confidence)
                                                    if confidence is not None
                                                    else None
                                                ),
                                            )
                                        if not ns_key:
                                            adapter._last_completed_main_step_execute_prose = (
                                                widget.last_completed_execute_prose
                                            )
                                    if adapter._set_spinner and not clarification_pending:
                                        await _maybe_set_thinking_spinner(
                                            adapter,
                                            clarification_pending=clarification_pending,
                                        )
                                    continue

                            # LLM call boundary — signal the step card to start
                            # a new reasoning line so reasoning from different
                            # LLM calls within a step doesn't merge into one row.
                            if event_type == LLM_CALL_BOUNDARY:
                                widget = None
                                if ns_key:
                                    widget = adapter._step_by_namespace.get(ns_key)
                                if widget is None:
                                    for step_widget in adapter._current_step_messages.values():
                                        if step_widget._status == "running":  # noqa: SLF001
                                            widget = step_widget
                                            break
                                if widget is not None and hasattr(
                                    widget, "start_new_reasoning_line"
                                ):
                                    widget.start_new_reasoning_line()
                                continue

                            if event_type == STRANGE_LOOP_PLAN_PHASE:
                                label = str(data.get("label", "")).strip()
                                _apply_backend_loop_tokens_event(
                                    adapter,
                                    data,
                                    source="plan_phase",
                                )
                                if label and adapter._set_spinner:
                                    await adapter._set_spinner(map_plan_phase_spinner_label(label))
                                elif label:
                                    adapter._update_status(label)
                                continue

                            if event_type == WIRED_SUBAGENT_STARTED:
                                await _mount_orphan_subagent_card(
                                    adapter,
                                    subagent=str(data.get("subagent") or ""),
                                    invocation_id=str(data.get("invocation_id") or ""),
                                    step_id=str(data.get("step_id") or ""),
                                    description=str(data.get("description") or ""),
                                )
                                # Orphan card owns progress; demote thinking row (RFC-628 III).
                                if adapter._set_spinner and not clarification_pending:
                                    await adapter._set_spinner(None)
                                continue

                            if event_type in (
                                WIRED_SUBAGENT_COMPLETED,
                                WIRED_SUBAGENT_FAILED,
                                WIRED_SUBAGENT_CANCELLED,
                            ):
                                success = event_type == WIRED_SUBAGENT_COMPLETED
                                summary = str(
                                    data.get("summary")
                                    or (
                                        "Done"
                                        if success
                                        else (
                                            "Cancelled"
                                            if event_type == WIRED_SUBAGENT_CANCELLED
                                            else "Failed"
                                        )
                                    )
                                ).strip()
                                _complete_orphan_subagent_card(
                                    adapter,
                                    invocation_id=str(data.get("invocation_id") or ""),
                                    success=success,
                                    duration_ms=int(data.get("duration_ms") or 0),
                                    summary=summary or ("Done" if success else "Failed"),
                                )
                                if adapter._set_spinner and not clarification_pending:
                                    await adapter._set_spinner(None)
                                continue

                            if event_type == STRANGE_LOOP_REASONED:
                                assessment_reasoning = str(
                                    data.get("assessment_reasoning", "")
                                ).strip()
                                plan_reasoning = str(data.get("plan_reasoning", "")).strip()
                                if not assessment_reasoning and not plan_reasoning:
                                    continue
                                pending_text = pending_text_by_namespace.get(ns_key, "")
                                if pending_text:
                                    await _flush_assistant_text_ns(
                                        adapter,
                                        pending_text,
                                        ns_key,
                                        assistant_message_by_namespace,
                                        router=router,
                                    )
                                    pending_text_by_namespace[ns_key] = ""
                                    assistant_message_by_namespace.pop(ns_key, None)
                                pa_raw = data.get("plan_action", "")
                                plan_action = pa_raw if pa_raw in ("keep", "new") else ""
                                plan_widget = CognitionReasonMessage(
                                    status=str(data.get("status", "")),
                                    iteration=int(data.get("iteration", 0)),
                                    plan_action=str(plan_action),
                                    assessment_reasoning=assessment_reasoning,
                                    plan_reasoning=plan_reasoning,
                                    id=f"plan-{uuid.uuid4().hex[:8]}",
                                )
                                await adapter._mount_message(plan_widget)
                                continue

                            if ns_key and not is_step_card_tool_scope(ns_key=ns_key):
                                router.on_subgraph_namespace(ns_key)
                            # orphan intake-only wire events carry invocation_id
                            # without a task-namespace binding.
                            if (
                                event_type.startswith("soothe.subagent.")
                                and is_allowlisted_subagent_event_type(event_type)
                                and _route_orphan_wire_event(
                                    adapter,
                                    event_type=event_type,
                                    data=data,
                                )
                            ):
                                continue
                            task_scope = router.resolve_task_scope(ns_key)
                            if (
                                task_scope
                                and event_type.startswith("soothe.subagent.")
                                and is_allowlisted_subagent_event_type(event_type)
                            ):
                                if _route_subagent_wire_event(
                                    adapter,
                                    event_type=event_type,
                                    data=data,
                                    task_scope=task_scope,
                                ):
                                    continue
                finally:
                    await ui_coalesce.after_chunk()

        await run_turn_pipeline(
            chunk_source,
            lambda raw: prepare_turn_chunk(prep_state, raw),
            _apply_turn_chunk,
            latency_stats=ev_stats.latency,
        )

        await ui_coalesce.flush_final()

        # Last resort: the daemon may end the stream without a terminal frame
        # (cancel, worker crash, dropped frame). Never leave a synthesis card
        # stuck in streaming state with unrendered markdown.
        await _finalize_goal_completion_streams(
            adapter,
            goal_completion_stream_by_namespace=goal_completion_stream_by_namespace,
            assistant_message_by_namespace=assistant_message_by_namespace,
            goal_loop_start_monotonic=goal_loop_start_monotonic,
            turn_start_monotonic=start_time,
        )

        # Reset summarization state if stream ended mid-summarization
        # (e.g. middleware error, stream exhausted before regular chunks).
        if summarization_in_progress:
            summarization_in_progress = False
            try:
                await adapter._mount_message(SummarizationMessage())
            except Exception:
                logger.debug(
                    "Failed to mount summarization notification",
                    exc_info=True,
                )
            await _maybe_set_thinking_spinner(adapter, clarification_pending=clarification_pending)

        # Flush any remaining text from all namespaces (parallelized)
        flush_tasks: list[Any] = []
        for ns_key, pending_text in list(pending_text_by_namespace.items()):
            if pending_text:
                flush_tasks.append(
                    _flush_assistant_text_ns(
                        adapter,
                        pending_text,
                        ns_key,
                        assistant_message_by_namespace,
                        router=router,
                    )
                )
        if flush_tasks:
            await asyncio.gather(*flush_tasks)
        pending_text_by_namespace.clear()
        assistant_message_by_namespace.clear()
        task_loop_assistant_by_tcid.clear()

        # Buffered tools without a step card: do not mount standalone tool cards.
        routed_orphan = _route_pending_main_tools_to_orphans(adapter, router)
        routed_main = router.route_pending_main_tools(
            adapter._current_step_messages,
            adapter._tool_to_step,
            adapter._tool_display_by_call_id,
        )
        routed_sub = _route_pending_subgraph_tools(adapter, router)
        pending_sub = router.pending_subgraph_tools()
        if router.pending_main_tool_count or pending_sub or routed_orphan:
            logger.debug(
                "Stream-end tool buffer: routed_main=%d dropped_main=%d "
                "routed_sub=%d dropped_sub=%d routed_orphan=%d",
                routed_main,
                router.pending_main_tool_count,
                routed_sub,
                len(pending_sub),
                routed_orphan,
            )

        # Safety net: finalize any steps/tools still in-flight (e.g. worker
        # crash sent a soothe.error.* event but step_completed was never
        # emitted, or stream ended before matching results arrived).
        # Skip in three RFC-622 / RFC-623 cases where the loop is
        # intentionally suspended on ``await_clarification`` rather than
        # crashed:
        #   1. The local turn flag is set (``clarification_pending``).
        #   2. The persisted adapter flag is set (the answered event might
        #      have arrived this turn but a fresh request is queued for the
        #      next turn).
        #   3. Any step card is currently in the awaiting-answer ``pending``
        #      state (set by ``set_awaiting_clarification``); finalizing
        #      those would replace the question UI with "Stream ended
        #      unexpectedly".
        awaiting_step = any(
            getattr(w, "_status", "") == "pending" for w in adapter._current_step_messages.values()
        )
        skip_safety_net = (
            clarification_pending
            or bool(getattr(adapter, "_clarification_pending", False))
            or awaiting_step
        )
        if not skip_safety_net:
            # Only treat truly running cards / unbound tools as unexpected
            # stream-end failures. Completed cards often linger in
            # ``_current_step_messages`` after late display-card registration;
            # finalizing those would overwrite a success plan-panel footer.
            in_flight_steps = any(
                _step_card_is_in_flight(w) for w in adapter._current_step_messages.values()
            )
            has_pending_tools = bool(adapter._tool_to_step)
            goal_still_open = (
                adapter._goal_tree_message is not None
                and adapter._goal_tree_message._loop_executing()
            )
            if in_flight_steps or has_pending_tools:
                stream_end_error = _stream_end_pending_error_message(adapter, daemon_session)
                # Tools first (mark errors); steps own the single goal-footer interrupt.
                if has_pending_tools:
                    adapter.finalize_pending_tools_with_error(
                        stream_end_error,
                        interrupt_goal_tree=False,
                    )
                adapter.finalize_pending_steps_with_error(
                    stream_end_error,
                    only_in_flight=True,
                    interrupt_goal_tree=goal_still_open,
                )
            elif goal_still_open:
                stream_end_error = _stream_end_pending_error_message(adapter, daemon_session)
                adapter._goal_tree_message.set_interrupted(stream_end_error)
            else:
                # Goal already terminal: drop stale completed registry quietly.
                _clear_adapter_step_tool_registry(adapter)
            if adapter._set_spinner and not clarification_pending:
                await adapter._set_spinner(None)

        # Completed-turn follow-up: a turn that ended with a parked
        # user-confirmed handoff (goal completion mounted, loop not
        # suspended) mounts the follow-up bar so the operator confirms
        # execution (agent or plan mode) or dismisses the handoff. Any
        # interaction mode can produce one — ask verdicts and
        # execute-origin clarification answers alike — so the pending
        # handoff, not the turn's mode, is the mount condition.
        if _follow_up_bar_due(adapter, skip_safety_net=skip_safety_net):
            try:
                bar = ModeFollowUpBar(follow_on=adapter._pending_follow_on)
                await adapter._mount_message(bar)
                # The operator owes a decision: route keyboard focus to the
                # bar like the docked head card so its keys work without a click.
                bar.claim_keyboard_focus()
            except Exception:  # noqa: BLE001 — resilient adapter error handling
                logger.debug("Failed to mount follow-up bar", exc_info=True)

    except (asyncio.CancelledError, KeyboardInterrupt):
        app_exiting = bool(is_shutting_down()) if is_shutting_down is not None else False
        await _finalize_goal_completion_streams(
            adapter,
            goal_completion_stream_by_namespace=goal_completion_stream_by_namespace,
            assistant_message_by_namespace=assistant_message_by_namespace,
            goal_loop_start_monotonic=goal_loop_start_monotonic,
            turn_start_monotonic=start_time,
        )
        await _handle_interrupt_cleanup(
            adapter=adapter,
            config=config,
            daemon_session=daemon_session,
            pending_text_by_namespace=pending_text_by_namespace,
            turn_stats=turn_stats,
            start_time=start_time,
            app_exiting=app_exiting,
        )
        _log_turn_event_stats(ev_stats, turn_stats, daemon_session)
        return turn_stats

    except Exception:
        raise

    # Update token count and return stats
    turn_stats.wall_time_seconds = time.monotonic() - start_time
    _log_turn_event_stats(ev_stats, turn_stats, daemon_session)

    await _report_and_persist_tokens(
        adapter,
        config,
        daemon_session=daemon_session,
        turn_stats=turn_stats,
    )
    return turn_stats


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

__all__ = [
    "TextualUIAdapter",
    "execute_task_textual",
    "print_usage_table",
    "ModelStats",
    "SessionStats",
    "SpinnerStatus",
    "format_token_count",
    "STRANGE_LOOP_COMPLETED",
    "STRANGE_LOOP_STARTED",
    "STRANGE_LOOP_STEP_COMPLETED",
    "STRANGE_LOOP_STEP_QUEUED",
    "STRANGE_LOOP_STEP_STARTED",
    "TurnToolUiCoalescer",
]
