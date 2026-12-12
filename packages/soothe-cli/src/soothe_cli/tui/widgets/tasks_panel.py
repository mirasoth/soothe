"""Background-task panel for the `/tasks` command.

Unified operator view over daemon cron jobs and loops, projected by the
daemon's `task_snapshot` RPC (`soothe_daemon.runtime.task_view`). The panel is
a read model: it never mutates daemon state except for the explicit `c`
cancel action, which goes through the `cron_cancel` RPC.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, ClassVar

from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Static

from soothe_cli.display import theme
from soothe_cli.loops.sessions import format_relative_timestamp, format_timestamp
from soothe_cli.runtime.presentation.duration_format import format_duration_ms
from soothe_cli.runtime.presentation.id_format import abbreviate_compact_id
from soothe_cli.settings import get_glyphs, is_ascii_mode

if TYPE_CHECKING:
    from textual.app import ComposeResult
    from textual.events import Click

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_S = 2.0
"""Refresh cadence while the panel is open (mirrors the context viewer)."""

DEFAULT_TASK_LIMIT = 50
"""Per-section row cap requested from the daemon."""

_MAX_TITLE_LEN = 60
"""Title characters kept before ellipsis truncation."""

CANCELLABLE_STATUSES: frozenset[str] = frozenset({"pending", "running", "cancelling"})
"""Cron statuses the daemon accepts a cancel request for."""

_STATUS_TONES: dict[str, str] = {
    "pending": "dim",
    "running": "bold",
    "cancelling": "yellow",
    "completed": "green",
    "failed": "red",
    "cancelled": "dim",
}
"""Markup tone applied to the status cell per status value."""


def _status_glyph(status: str) -> str:
    """Return the status glyph for a task status.

    Args:
        status: Status value as projected by the daemon.

    Returns:
        Glyph from the active glyph set; unknown statuses fall back to a bullet.
    """
    glyphs = get_glyphs()
    return {
        "pending": glyphs.circle_empty,
        "running": glyphs.circle_filled,
        "cancelling": glyphs.warning,
        "completed": glyphs.checkmark,
        "failed": glyphs.error,
        "cancelled": glyphs.interrupted,
    }.get(status, glyphs.bullet)


def _one_line(value: object, *, max_len: int = _MAX_TITLE_LEN) -> str:
    """Collapse `value` onto one line, truncating with an ellipsis.

    Args:
        value: Raw text to normalize.
        max_len: Maximum rendered length.

    Returns:
        Single-line display string.
    """
    text = " ".join(str(value or "").split())
    if len(text) <= max_len:
        return text
    ellipsis = get_glyphs().ellipsis
    return text[: max(0, max_len - len(ellipsis))] + ellipsis


def _format_schedule(task: dict[str, Any]) -> str:
    """Render a cron job's schedule as a short label.

    Args:
        task: Projected cron-job task record.

    Returns:
        Schedule label such as `every 1h` or `cron 0 9 * * *`.
    """
    kind = str(task.get("schedule_kind") or "").strip()
    value = str(task.get("schedule_value") or "").strip()
    if kind in {"every", "cron", "at", "delay"}:
        return f"{kind} {value}".strip()
    return value or kind or "once"


def _job_meta(task: dict[str, Any]) -> str:
    """Build the dim metadata suffix for a cron-job row.

    Args:
        task: Projected cron-job task record.

    Returns:
        Bullet-joined metadata string (schedule, next/last run, run count, loop).
    """
    glyphs = get_glyphs()
    parts: list[str] = [_format_schedule(task)]

    next_run = format_timestamp(task.get("next_run"))
    if next_run:
        parts.append(f"next {next_run}")
    last_run = format_relative_timestamp(task.get("last_run"))
    if last_run:
        parts.append(f"last {last_run}")
    parts.append(f"runs {int(task.get('run_count') or 0)}")

    loop_id = str(task.get("loop_id") or "")
    if loop_id:
        marker = "live" if task.get("loop_live") else "idle"
        parts.append(f"loop {abbreviate_compact_id(loop_id, empty='-')} {marker}")

    return f" {glyphs.bullet} ".join(parts)


def _loop_meta(task: dict[str, Any]) -> str:
    """Build the dim metadata suffix for a loop row.

    Args:
        task: Projected loop task record.

    Returns:
        Bullet-joined metadata string (goals, duration, messages, updated).
    """
    glyphs = get_glyphs()
    parts: list[str] = [f"goals {int(task.get('goals') or 0)}"]

    duration_ms = int(task.get("duration_ms") or 0)
    if duration_ms:
        parts.append(format_duration_ms(duration_ms))

    human = int(task.get("human_messages") or 0)
    ai = int(task.get("ai_messages") or 0)
    if human or ai:
        parts.append(f"msgs {human}/{ai}")

    updated = format_relative_timestamp(task.get("updated_at"))
    if updated:
        parts.append(f"updated {updated}")

    return f" {glyphs.bullet} ".join(parts)


def build_task_line(task: dict[str, Any]) -> Content:
    """Render one projected task record as a single styled line.

    Args:
        task: Task record from the `task_snapshot` RPC.

    Returns:
        Styled `Content` line for a `TaskRow`.
    """
    kind = str(task.get("kind") or "")
    status = str(task.get("status") or "unknown").strip().lower()
    tone = _STATUS_TONES.get(status, "dim")
    glyph = _status_glyph(status)

    if kind == "cron_job":
        label = "cron"
        title = _one_line(task.get("title")) or "(no description)"
        meta = _job_meta(task)
    else:
        label = "loop"
        title = _one_line(task.get("title")) or abbreviate_compact_id(
            str(task.get("loop_id") or ""), empty="(no loop)"
        )
        meta = _loop_meta(task)

    return Content.from_markup(
        "$glyph [$tone]$status[/$tone] [dim]$label[/dim] $title [dim]$meta[/dim]",
        glyph=glyph,
        tone=tone,
        status=status,
        label=label,
        title=title,
        meta=meta,
    )


class TaskRow(Static):
    """One selectable task row in the tasks panel."""

    class Clicked(Message):
        """Message posted when a row is clicked."""

        def __init__(self, task_id: str, index: int) -> None:
            """Initialize the click message.

            Args:
                task_id: `task_id` of the clicked row.
                index: Flat index of the clicked row.
            """
            super().__init__()
            self.task_id = task_id
            self.index = index

    def __init__(self, task: dict[str, Any], index: int, *, selected: bool) -> None:
        """Initialize a task row.

        Args:
            task: Task record rendered by this row.
            index: Flat index of the row in the current list.
            selected: Whether the row starts highlighted.
        """
        classes = "task-row"
        if selected:
            classes += " task-row-selected"
        super().__init__(build_task_line(task), classes=classes)
        # `task` / `index` collide with Textual widget attributes; keep the
        # projection on row-scoped names.
        self.row_task = task
        self.row_task_id = str(task.get("task_id") or "")
        self.row_index = index

    def on_click(self, event: Click) -> None:
        """Select the row on click.

        Args:
            event: The click event.
        """
        event.stop()
        self.post_message(self.Clicked(self.row_task_id, self.row_index))


class TasksScreen(ModalScreen[None]):
    """Modal listing daemon cron jobs and loops with live polling.

    Keys: `↑/↓` (or `j/k`) move the selection, `r` refreshes now, `c` cancels
    the selected cron job, `q`/`Esc` closes.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "move_up", "Up", show=False, priority=True),
        Binding("k", "move_up", "Up", show=False, priority=True),
        Binding("down", "move_down", "Down", show=False, priority=True),
        Binding("j", "move_down", "Down", show=False, priority=True),
        Binding("r", "refresh", "Refresh", show=False, priority=True),
        Binding("c", "cancel_job", "Cancel job", show=False, priority=True),
        Binding("q", "close_panel", "Close", show=False, priority=True),
        Binding("escape", "close_panel", "Close", show=False, priority=True),
    ]

    CSS = """
    TasksScreen {
        align: center middle;
    }

    TasksScreen > Vertical {
        width: 96%;
        max-width: 120;
        height: 80%;
        background: $surface;
        border: solid $primary;
        padding: 1 2;
    }

    TasksScreen .tasks-title {
        text-style: bold;
        color: $primary;
        text-align: center;
    }

    TasksScreen .tasks-summary {
        height: 1;
        color: $text-muted;
        text-align: center;
        margin-bottom: 1;
    }

    TasksScreen .tasks-list {
        height: 1fr;
        min-height: 5;
        scrollbar-gutter: stable;
        background: $background;
    }

    TasksScreen .task-row {
        height: 1;
        padding: 0 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }

    TasksScreen .task-row:hover {
        background: $surface-lighten-1;
    }

    TasksScreen .task-row-selected {
        background: $primary;
        text-style: bold;
    }

    TasksScreen .tasks-empty {
        color: $text-muted;
        text-style: italic;
        text-align: center;
        margin-top: 2;
    }

    TasksScreen .tasks-help {
        height: 1;
        color: $text-muted;
        text-style: italic;
        text-align: center;
        margin-top: 1;
    }
    """

    def __init__(
        self,
        daemon_session: Any = None,
        *,
        interval: float = DEFAULT_POLL_INTERVAL_S,
        limit: int = DEFAULT_TASK_LIMIT,
    ) -> None:
        """Initialize the tasks panel.

        Args:
            daemon_session: `TuiDaemonSession` used for `task_snapshot` /
                `cron_cancel` RPCs.
            interval: Poll interval in seconds.
            limit: Per-section row cap requested from the daemon.
        """
        super().__init__()
        self._daemon_session = daemon_session
        self._interval = max(0.5, float(interval))
        self._limit = max(1, int(limit))
        self._tasks: list[dict[str, Any]] = []
        self._rows: list[TaskRow] = []
        self._selected_task_id: str = ""
        self._selected_index = 0
        self._refresh_in_flight = False
        self._degraded = False
        self._refresh_timer: Any = None

    def compose(self) -> ComposeResult:
        """Compose the panel layout.

        Yields:
            Widgets for the tasks panel UI.
        """
        with Vertical():
            yield Static("Background tasks", classes="tasks-title", id="tasks-title")
            yield Static("Loading…", classes="tasks-summary", id="tasks-summary")
            with VerticalScroll(classes="tasks-list", id="tasks-list"):
                yield Static("Loading tasks…", classes="tasks-empty", id="tasks-loading")
            yield Static(self._build_help_text(), classes="tasks-help")

    def on_mount(self) -> None:
        """Apply the ASCII border fallback and start polling."""
        if is_ascii_mode():
            container = self.query_one(Vertical)
            colors = theme.get_theme_colors(self)
            container.styles.border = ("ascii", colors.success)
        self._schedule_refresh()
        self._refresh_timer = self.set_interval(self._interval, self._schedule_refresh)

    def on_unmount(self) -> None:
        """Stop the poll timer when the panel goes away."""
        if self._refresh_timer is not None:
            self._refresh_timer.stop()
            self._refresh_timer = None

    def _build_help_text(self) -> str:
        """Build the footer help line."""
        glyphs = get_glyphs()
        return (
            f"{glyphs.arrow_up}/{glyphs.arrow_down} navigate"
            f" {glyphs.bullet} R refresh"
            f" {glyphs.bullet} C cancel job"
            f" {glyphs.bullet} Esc close"
        )

    def _build_summary(self) -> str:
        """Build the one-line summary above the list."""
        if self._degraded:
            return "Daemon task snapshot unavailable"
        jobs = sum(1 for task in self._tasks if task.get("kind") == "cron_job")
        loops = len(self._tasks) - jobs
        live = sum(1 for task in self._tasks if task.get("live"))
        return f"{jobs} jobs {get_glyphs().bullet} {loops} loops {get_glyphs().bullet} {live} live"

    # ── polling ────────────────────────────────────────────────────────

    def _schedule_refresh(self) -> None:
        """Queue a snapshot fetch unless one is already in flight."""
        if not self.is_attached or self._refresh_in_flight:
            return
        self.run_worker(self._async_refresh(), exclusive=False, group="tasks-panel")

    async def _async_refresh(self) -> None:
        """Fetch one snapshot and rebuild the rows."""
        self._refresh_in_flight = True
        try:
            snapshot = None
            if self._daemon_session is not None:
                try:
                    snapshot = await self._daemon_session.fetch_task_snapshot(limit=self._limit)
                except Exception:
                    logger.warning("task_snapshot fetch failed", exc_info=True)
                    snapshot = None
            self._degraded = snapshot is None
            if snapshot is not None:
                tasks = snapshot.get("tasks")
                self._tasks = (
                    [task for task in tasks if isinstance(task, dict)]
                    if isinstance(tasks, list)
                    else []
                )
            await self._rebuild_rows()
        finally:
            self._refresh_in_flight = False

    async def _rebuild_rows(self) -> None:
        """Replace the row widgets, preserving the selected task when possible."""
        try:
            scroll = self.query_one("#tasks-list", VerticalScroll)
            summary = self.query_one("#tasks-summary", Static)
        except NoMatches:
            return

        self._sync_selected_index()
        summary.update(self._build_summary())

        rows: list[TaskRow] = [
            TaskRow(task, index, selected=index == self._selected_index)
            for index, task in enumerate(self._tasks)
        ]
        with self.app.batch_update():
            await scroll.remove_children()
            if rows:
                self._rows = rows
                await scroll.mount(*rows)
            else:
                self._rows = []
                message = (
                    "Daemon task snapshot unavailable."
                    if self._degraded
                    else "No scheduled jobs or loops yet."
                )
                await scroll.mount(Static(message, classes="tasks-empty"))

        if self._rows:
            self.call_after_refresh(self._scroll_selected_into_view)

    def _sync_selected_index(self) -> None:
        """Resolve the selected index from the selected task id."""
        if not self._tasks:
            self._selected_index = 0
            return
        for index, task in enumerate(self._tasks):
            if str(task.get("task_id") or "") == self._selected_task_id:
                self._selected_index = index
                return
        self._selected_index = min(self._selected_index, len(self._tasks) - 1)
        self._selected_task_id = str(self._tasks[self._selected_index].get("task_id") or "")

    def _scroll_selected_into_view(self) -> None:
        """Scroll the selected row into view without animation."""
        if 0 <= self._selected_index < len(self._rows):
            self._rows[self._selected_index].scroll_visible(animate=False)

    def _selected_task(self) -> dict[str, Any] | None:
        """Return the currently selected task record, if any."""
        if 0 <= self._selected_index < len(self._tasks):
            return self._tasks[self._selected_index]
        return None

    # ── actions ────────────────────────────────────────────────────────

    def _move_selection(self, delta: int) -> None:
        """Move the selection by `delta` rows.

        Args:
            delta: Positions to move (negative for up, positive for down).
        """
        if not self._rows:
            return
        count = len(self._rows)
        old_index = self._selected_index
        new_index = (old_index + delta) % count
        self._selected_index = new_index
        self._selected_task_id = str(self._tasks[new_index].get("task_id") or "")

        self._rows[old_index].remove_class("task-row-selected")
        self._rows[new_index].add_class("task-row-selected")
        self._rows[new_index].scroll_visible(animate=False)

    def action_move_up(self) -> None:
        """Move the selection up."""
        self._move_selection(-1)

    def action_move_down(self) -> None:
        """Move the selection down."""
        self._move_selection(1)

    def action_refresh(self) -> None:
        """Refresh the snapshot now."""
        if self._refresh_in_flight:
            return
        self.run_worker(self._async_refresh(), exclusive=False, group="tasks-panel")

    def action_cancel_job(self) -> None:
        """Cancel the selected cron job (no-op for loop rows)."""
        task = self._selected_task()
        if task is None:
            return
        if task.get("kind") != "cron_job":
            self.app.notify("Only cron jobs can be cancelled here.", severity="warning")
            return
        status = str(task.get("status") or "").strip().lower()
        if status not in CANCELLABLE_STATUSES:
            self.app.notify(f"Job is already {status or 'finished'}.", severity="warning")
            return
        job_id = str(task.get("job_id") or "")
        if not job_id:
            return
        self.run_worker(self._cancel_job(job_id), exclusive=False, group="tasks-panel-cancel")

    async def _cancel_job(self, job_id: str) -> None:
        """Issue `cron_cancel` and refresh the snapshot.

        Args:
            job_id: Cron job identifier to cancel.
        """
        if self._daemon_session is None:
            self.app.notify("Not connected to the daemon.", severity="warning")
            return
        try:
            accepted = await self._daemon_session.cancel_cron_job(job_id)
        except Exception:
            logger.warning("cron_cancel failed for %s", job_id, exc_info=True)
            self.app.notify("Cancel request failed.", severity="error")
            return
        self.app.notify(
            f"Cancel requested for job {abbreviate_compact_id(job_id, empty=job_id)}."
            if accepted
            else "Daemon refused the cancel request.",
            severity="information" if accepted else "warning",
        )
        await self._async_refresh()

    def action_close_panel(self) -> None:
        """Dismiss the panel."""
        self.dismiss(None)

    def on_task_row_clicked(self, event: TaskRow.Clicked) -> None:
        """Select the clicked row.

        Args:
            event: The row click message.
        """
        if 0 <= event.index < len(self._tasks):
            self._selected_index = event.index
            self._selected_task_id = event.task_id
            for index, row in enumerate(self._rows):
                row.set_class(index == event.index, "task-row-selected")


__all__ = [
    "CANCELLABLE_STATUSES",
    "DEFAULT_POLL_INTERVAL_S",
    "DEFAULT_TASK_LIMIT",
    "TaskRow",
    "TasksScreen",
    "build_task_line",
]
