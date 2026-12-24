"""SootheApp: main Textual application class, composed from mixin modules."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from textual.app import ComposeResult
    from textual.timer import Timer
    from textual.worker import Worker

    from soothe_cli.config import CLIConfig
    from soothe_cli.runtime.transport.session import TuiDaemonSession
    from soothe_cli.tui.skills.load import ExtendedSkillMetadata
    from soothe_cli.tui.textual_adapter import TextualUIAdapter

from textual.app import App
from textual.binding import Binding, BindingType
from textual.containers import Container, Vertical, VerticalScroll
from textual.message import Message

from soothe_cli.display import theme
from soothe_cli.display.tips import TipRotator
from soothe_cli.runtime.state.session_stats import SessionStats
from soothe_cli.tui.app._execution import _ExecutionMixin
from soothe_cli.tui.app._history import _HistoryMixin
from soothe_cli.tui.app._messages_mixin import _MessagesMixin
from soothe_cli.tui.app._model import _ModelMixin
from soothe_cli.tui.app._startup import _StartupMixin
from soothe_cli.tui.app._theme_prefs import _load_theme_preference
from soothe_cli.tui.app._types import (
    DeferredAction,
    QueuedMessage,
    TextualSessionState,
)
from soothe_cli.tui.app._ui import _UIMixin
from soothe_cli.tui.composer_mode import normalize_composer_mode
from soothe_cli.tui.focus import FocusCoordinator
from soothe_cli.tui.widgets.approval_dock import ApprovalDockBar
from soothe_cli.tui.widgets.chat_input import ChatInput
from soothe_cli.tui.widgets.loading import LoadingWidget, TipRow
from soothe_cli.tui.widgets.message_store import MessageStore
from soothe_cli.tui.widgets.messages import AssistantMessage
from soothe_cli.tui.widgets.pinned_goal_bar import PinnedGoalBar
from soothe_cli.tui.widgets.plan_quick_view_overlay import PlanQuickViewOverlay
from soothe_cli.tui.widgets.queued_goals_bar import QueuedGoalsBar
from soothe_cli.tui.widgets.status import StatusBar
from soothe_cli.tui.widgets.welcome import WelcomeBanner

logger = logging.getLogger(__name__)
_monotonic = time.monotonic


class SootheApp(
    App,
    _StartupMixin,
    _HistoryMixin,
    _ModelMixin,
    _ExecutionMixin,
    _UIMixin,
    _MessagesMixin,
):
    """Main Textual application for Soothe.

    SOOTHE: Migrated from Soothe, now connects to Soothe daemon backend.
    """

    TITLE = "Soothe"  # SOOTHE: Changed title
    """Textual application title."""

    CSS_PATH = "app.tcss"
    """Path to the Textual CSS stylesheet for the app layout."""

    ENABLE_COMMAND_PALETTE = False
    """Disable Textual's built-in command palette in favor of the custom slash
    command system."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "dismiss_ui", "Dismiss", show=False, priority=True),
        Binding(
            "ctrl+c",
            "quit_or_interrupt",
            "Quit/Interrupt",
            show=False,
            priority=True,
        ),
        Binding("ctrl+d", "quit_app", "Quit", show=False, priority=True),
        Binding(
            "shift+tab",
            "shift_tab",
            "Previous filter",
            show=False,
            priority=True,
        ),
        Binding(
            "ctrl+o",
            "toggle_tool_output",
            "Toggle Tool Output",
            show=False,
            priority=True,
        ),
        Binding(
            "ctrl+x",
            "open_editor",
            "Open Editor",
            show=False,
            priority=True,
        ),
        Binding(
            "ctrl+y",
            "copy_selection",
            "Copy Selection",
            show=False,
        ),
        Binding(
            "ctrl+t",
            "toggle_plan_quick_view",
            "Plan View",
            show=False,
            priority=True,
        ),
        Binding(
            "ctrl+g",
            "toggle_pinned_goal",
            "Toggle Pinned Goal",
            show=False,
            priority=True,
        ),
        Binding(
            "ctrl+q",
            "focus_queued_goals",
            "Focus Queued Goals",
            show=False,
            priority=True,
        ),
        Binding(
            "ctrl+r",
            "focus_approvals",
            "Review Approvals",
            show=False,
            priority=True,
        ),
    ]
    """App-level keybindings for dismiss, quit, and navigation."""

    class ServerStartFailed(Message):
        """Posted when daemon bootstrap or background connection fails."""

        def __init__(self, error: Exception) -> None:  # noqa: D107
            super().__init__()
            self.error = error

    class DaemonReady(Message):
        """Posted by the background daemon-connect worker on success."""

        def __init__(self, session: TuiDaemonSession, status_event: dict[str, Any]) -> None:  # noqa: D107
            super().__init__()
            self.session = session
            self.status_event = status_event

    def __init__(
        self,
        *,
        daemon_config: CLIConfig,
        assistant_id: str | None = None,
        cwd: str | Path | None = None,
        resume_loop_id: str | None = None,
        initial_prompt: str | None = None,
        initial_skill: str | None = None,
        mcp_server_info: list[dict[str, Any]] | None = None,
        profile_override: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the Textual application (daemon-backed execution only)."""
        super().__init__(**kwargs)

        # Wheel/trackpad step in terminal rows. Textual reads this instance
        # attribute for pointer scrolling; its 2.0 default is too slow for
        # long transcripts, and the class-level constant is not consumed.
        self.scroll_sensitivity_y: float = 5.0

        self._register_custom_themes()

        # Apply saved theme preference (or default)
        self.theme = _load_theme_preference()

        self._assistant_id = assistant_id

        self._cwd = str(cwd) if cwd else str(Path.cwd())

        # Active StrangeLoop id; LangGraph stores it as configurable.thread_id.
        # Named `_lc_loop_id` to avoid colliding with Textual's App._thread_id.
        self._lc_loop_id = resume_loop_id

        self._initial_prompt = initial_prompt

        self._initial_skill = (
            initial_skill.strip().lower() if initial_skill and initial_skill.strip() else None
        )

        self._mcp_server_info = mcp_server_info

        self._profile_override = profile_override

        self._daemon_config = daemon_config

        self._show_sprite = bool(getattr(daemon_config, "show_sprite", True))
        """Whether the thinking-row slime duet is shown (CLIConfig/env knob)."""

        self._daemon_session: TuiDaemonSession | None = None

        self._daemon_skills_wire: list[dict[str, Any]] = []
        """Cached ``skills_list_response`` rows when the TUI uses ``TuiDaemonSession``."""

        self._preloaded_model_data: (
            tuple[list[tuple[str, str]], str | None, dict[str, dict[str, Any]]] | None
        ) = None
        """Cached ``/model`` selector data from startup ``models_list`` prewarm."""

        self._wire_credential_map: dict[str, bool | None] | None = None
        """Provider credential flags paired with ``_preloaded_model_data``."""

        self._connecting = True

        self._sandbox_type: str | None = None

        self._model_override: str | None = None

        self._model_params_override: dict[str, Any] | None = None

        self._router_profile_override: str | None = None

        # Composer mode (Auto / Manual / Plan / Ask). Seeded from --mode (CLIConfig)
        # when passed; otherwise re-seeded from the daemon's configured default
        # clarification mode once the daemon is ready (on_soothe_app_daemon_ready).
        # Falls back to "auto" only when the daemon is unreachable.
        self._composer_mode: str = normalize_composer_mode(
            getattr(daemon_config, "clarification_mode", None)
        )

        self._mcp_tool_count = sum(len(s.tools) for s in (mcp_server_info or []))

        self._status_bar: StatusBar | None = None
        self._tip_row: TipRow | None = None
        self._default_session_tip: str = ""
        self._status_notification_timer: Timer | None = None
        self._status_notification_active = False
        # Rotating tip source + interval timer for the thinking row.
        self._tip_rotator: TipRotator = TipRotator()
        self._tip_rotation_timer: Timer | None = None

        self._chat_input: ChatInput | None = None
        self._plan_quick_view_overlay: PlanQuickViewOverlay | None = None

        self._focus_coordinator = FocusCoordinator(self)
        """Single arbiter for automatic focus requests (soothe_cli.tui.focus).

        Instantiated in ``__init__`` — earlier than ``_post_paint_init`` — so
        every focus request source (dock, cards, chat input) can reach it from
        the first mount onward."""

        self._session_state: TextualSessionState | None = None

        self._ui_adapter: TextualUIAdapter | None = None

        # Agent task tracking for interruption
        self._agent_worker: Worker[None] | None = None

        self._agent_running = False

        self._turn_generation = 0
        """Monotonic token identifying the agent worker that owns cleanup."""

        self._bg_event_worker: Worker[None] | None = None
        """Background daemon event consumer worker (cancelled on active turn start)."""

        self._server_startup_error: str | None = None
        """Set when daemon bootstrap fails; persists for the session lifetime."""

        self._shell_process: asyncio.subprocess.Process | None = None
        """Shell command process tracking for interruption (! commands)."""

        self._shell_worker: Worker[None] | None = None

        self._shell_running = False

        # Double Ctrl+C exit tracking: timestamp of the first idle Ctrl+C.
        # Second press within the timeout window exits the TUI.
        self._ctrl_c_pressed_time: float | None = None
        self._CTRL_C_EXIT_TIMEOUT = 3.0

        self._loading_widget: LoadingWidget | None = None

        self._connect_spinner_start_mono: float | None = None
        """Monotonic anchor for startup daemon-connect elapsed time in the thinking row."""

        self._loop_token_scope_id: str | None = None
        """Loop id that ``_loop_*_tokens`` counters belong to."""

        self._loop_baseline_tokens: int = 0
        """Cumulative usage from completed goals (resume baseline)."""

        self._loop_goal_run_tokens: int = 0
        """Authoritative per-goal cumulative total from backend lifecycle events."""

        self._loop_turn_committed: bool = False
        """True once the active goal's usage has been folded into the baseline."""

        self._tokens_approximate: bool = False
        """Whether the cached token count is stale (interrupted generation)."""

        self._update_available: tuple[bool, str | None] = (False, None)
        """Update availability state — set by _check_for_updates, read on exit."""

        self._session_stats: SessionStats = SessionStats()
        """Cumulative usage stats across all turns in this session."""

        self._inflight_turn_stats: SessionStats | None = None
        """Stats for the currently executing turn.

        Held here so `exit()` can merge them synchronously before the event loop
        tears down (e.g. `Ctrl+D` during a pending tool call).
        """

        self._inflight_turn_start: float = 0.0
        """Monotonic timestamp when the current turn started."""

        self._pending_messages: deque[QueuedMessage] = deque()
        """User message queue for sequential processing."""

        self._daemon_epoch: str | None = None
        """Stable per-process daemon identity (`daemon_info.daemon_id`).

        Compared across (re)connections to detect a daemon restart
        None = unknown (never observed or RPC unavailable).
        """

        self._processing_pending = False

        self._loop_switching = False

        self._model_switching = False
        self._detaching = False
        self._shutdown_prepared = False

        self._deferred_actions: list[DeferredAction] = []
        """Deferred actions executed after the current busy state resolves."""

        self._message_store = MessageStore()
        """Message virtualization store."""

        self._loop_history_load_lock = asyncio.Lock()
        """Serialize resume history loads to prevent duplicate widget mounts."""

        self._loop_history_loaded_for: str | None = None
        """Loop id whose transcript was last painted by ``_load_loop_history``."""

        self._hydrate_scheduled = False
        """Whether a hydrate task has been queued via `call_later`."""

        self._hydrate_in_progress = False
        """Whether `_hydrate_messages_above` is currently running."""

        self._last_hydration_check_mono: float = 0.0
        """Monotonic timestamp of the last scroll-triggered hydration check."""

        self._pinned_goal_check_scheduled = False
        """Whether a pinned-goal visibility check has been queued via `call_later`."""

        self._deferred_assistant_renders: deque[tuple[AssistantMessage, str]] = deque()
        """Queue of hydrated assistant cards pending markdown render."""

        self._assistant_render_drain_scheduled = False
        """Whether assistant render-drain has been scheduled."""

        self._assistant_render_drain_in_progress = False
        """Whether assistant render-drain is currently active."""

        self._startup_task: asyncio.Task[None] | None = None
        """Startup task reference (set in on_mount)."""

        self._discovered_skills: list[ExtendedSkillMetadata] = []
        """Cached skill metadata from daemon RPC (populated by startup
        discovery worker, refreshed on `/reload`).
        """

        # Lazily imported here to avoid pulling image dependencies into
        # argument parsing paths.
        from soothe_cli.tui.input import MediaTracker

        self._image_tracker = MediaTracker()

    def exit(
        self,
        result: Any = None,
        return_code: int = 0,
        message: Any = None,
    ) -> None:
        """Exit with Soothe shutdown prep.

        `App.exit` appears before `_MessagesMixin` in the MRO, so this
        delegate ensures custom teardown (worker cancel, stats merge) runs for
        every quit path.
        """
        _MessagesMixin.exit(self, result=result, return_code=return_code, message=message)

    def _runtime_backend_ready(self) -> bool:
        """Return whether the app has a connected daemon session."""
        return self._daemon_session is not None

    def set_default_session_tip(self, tip: str) -> None:
        """Persist and render the fallback tip shown when no notification is active."""
        cleaned = (tip or "").strip()
        self._default_session_tip = cleaned
        if self._tip_row is not None and not self._status_notification_active:
            self._tip_row.set_tip(cleaned)

    def start_tip_rotation(self, interval: float = 12.0) -> None:
        """Cycle through rotating tips in the thinking row at a fixed interval.

        Args:
        interval: Seconds between tip rotations.
        """
        self.stop_tip_rotation()
        self._tip_rotation_timer = self.set_interval(interval, self._rotate_session_tip)

    def stop_tip_rotation(self) -> None:
        """Cancel the rotating-tip interval timer if one is running."""
        if self._tip_rotation_timer is not None:
            with suppress(Exception):
                self._tip_rotation_timer.stop()
            self._tip_rotation_timer = None

    def _rotate_session_tip(self) -> None:
        """Advance to the next tip and push it to the thinking row.

        Transient notifications take precedence: rotation is skipped while a
        notification is active so it can run its timeout uninterrupted.
        """
        if self._status_notification_active:
            return
        self.set_default_session_tip(self._tip_rotator.next_tip())

    def _set_status_notification(self, message: str, *, timeout: float | None = None) -> None:
        """Render a transient notification in the thinking-row tip area."""
        text = (message or "").strip()
        if not text:
            return
        if self._status_notification_timer is not None:
            with suppress(Exception):
                self._status_notification_timer.stop()
            self._status_notification_timer = None
        self._status_notification_active = True
        if self._tip_row is not None:
            self._tip_row.set_notification(text)

        duration = timeout if timeout and timeout > 0 else 3.0
        self._status_notification_timer = self.set_timer(duration, self._clear_status_notification)

    def _clear_status_notification(self) -> None:
        """Restore the default tip after transient notification timeout."""
        self._status_notification_timer = None
        self._status_notification_active = False
        if self._tip_row is not None:
            self._tip_row.set_tip(self._default_session_tip)

    def notify(  # type: ignore[override]
        self,
        message: Any,
        *,
        title: str = "",
        severity: str = "information",
        timeout: float | None = None,
        markup: bool = True,  # noqa: ARG002
    ) -> None:
        """Display notifications in the thinking-row tip area instead of toast bubbles."""
        text = str(message or "").strip()
        if not text:
            return
        if title:
            text = f"{title}: {text}"
        if severity and severity.lower() in {"warning", "error"}:
            text = f"{severity.title()}: {text}"
        self._set_status_notification(text, timeout=timeout)

    def get_theme_variable_defaults(self) -> dict[str, str]:
        """Return custom CSS variable defaults for the current theme.

        Most styling uses Textual's built-in variables (`$primary`,
        `$text-muted`, `$error-muted`, etc.). This override injects the
        app-specific variables (`$mode-bash`, `$mode-command`, `$cognition`)
        that have no Textual equivalent.

        Returns:
        Dict of CSS variable names to hex color values.
        """
        colors = theme.get_theme_colors(self)
        return theme.get_css_variable_defaults(colors=colors)

    def compose(self) -> ComposeResult:
        """Compose the application layout.

        Yields:
        UI components for the main chat area and status bar.
        """
        # Pinned goal bar — docks to the top of the screen. Hidden by
        # default; appears when the user scrolls away from the bottom.
        yield PinnedGoalBar(id="pinned-goal")
        # Main chat area with scrollable messages
        # VerticalScroll tracks user scroll intent for better auto-scroll behavior
        with VerticalScroll(id="chat"):
            with Vertical(id="chat-body"):
                yield WelcomeBanner(
                    loop_id=self._lc_loop_id,
                    mcp_tool_count=self._mcp_tool_count,
                    id="welcome-banner",
                )
                yield Container(id="messages")
        # In-flow plan panel lives inside #bottom-app-container, directly
        # above the thinking row (below the approval dock and queued-goals
        # bar) so it always sits between the thinking row and the other
        # bottom containers. Expanding it shrinks #chat instead of covering
        # the chrome. Auto-shows while a goal is executing when
        # CLIConfig.plan_panel_default_visible is True (--plan-panel);
        # default is False (hidden, Ctrl+t to open).
        plan_visible = getattr(self._daemon_config, "plan_panel_default_visible", False)
        with Container(id="bottom-app-container"):
            # Approval dock (IG-796) — inside the docked bottom container,
            # directly above the queued-goals bar. Hidden while empty; holds
            # pending clarification/approval cards head-first so they are
            # never flushed by transcript updates. Same non-stacking rationale
            # as the queue bar below (Textual overlaps same-edge docks).
            yield ApprovalDockBar(id="approval-dock")
            # Queued goals bar — inside the docked bottom container, above
            # the plan quick-view, thinking row and chat input. Hidden when
            # the queue is empty; shows all pending queued goals as
            # selectable rows. Placed inside #bottom-app-container (rather
            # than as a separate docked sibling) because Textual does not
            # stack multiple docked-to-same-edge widgets — they overlap
            # instead.
            yield QueuedGoalsBar(id="queued-goals")
            yield PlanQuickViewOverlay(
                id="plan-quick-view-overlay",
                default_visible=plan_visible,
            )
            with Container(id="thinking-status"):
                yield TipRow(id="tip-row")
            yield ChatInput(
                cwd=self._cwd,
                image_tracker=self._image_tracker,
                id="input-area",
            )
            yield StatusBar(cwd=self._cwd, id="status-bar")
