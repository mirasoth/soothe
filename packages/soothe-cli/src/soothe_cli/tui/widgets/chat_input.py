"""Chat input widget for Soothe with autocomplete and history support."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from soothe_client.paths import SOOTHE_DATA_DIR
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.geometry import Offset
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import Static, TextArea

from soothe_cli.commands.command_registry import SLASH_COMMANDS
from soothe_cli.display import theme
from soothe_cli.display.media_utils import ImageData, VideoData
from soothe_cli.settings import (
    MODE_DISPLAY_GLYPHS,
    MODE_PREFIXES,
    PREFIX_TO_MODE,
    is_ascii_mode,
    newline_shortcut,
    paste_image_shortcut,
)
from soothe_cli.tui.focus import FocusPriority
from soothe_cli.tui.input import (
    IMAGE_PLACEHOLDER_PATTERN,
    VIDEO_PLACEHOLDER_PATTERN,
    abbreviate_pasted_input_display,
    command_token_span,
    compose_paste_into_input,
    should_abbreviate_pasted_input,
)
from soothe_cli.tui.widgets.autocomplete import (
    CompletionResult,
    FuzzyFileController,
    MultiCompletionManager,
    SlashCommandController,
)
from soothe_cli.tui.widgets.history import HistoryManager

logger = logging.getLogger(__name__)


def _default_history_path() -> Path:
    """Return the default history file path for TUI input navigation.

    Uses the shared global history file so CLI and TUI navigate the same input
    corpus. Extracted as a function so tests can monkeypatch it to a temp path.
    """
    return Path(SOOTHE_DATA_DIR) / "history.jsonl"


def _media_size_label(data: ImageData | VideoData) -> str:
    """Return a human-readable approximate size for a media payload.

    Args:
    data: Tracked image or video payload.

    Returns:
    Size label like "512 B", "800 KB", or "1.3 MB" (decoded estimate).
    """
    approx_bytes = max(len(data.base64_data) * 3 // 4, 0)
    if approx_bytes < 1024:
        return f"{approx_bytes} B"
    if approx_bytes < 1024 * 1024:
        return f"{approx_bytes / 1024:.0f} KB"
    return f"{approx_bytes / (1024 * 1024):.1f} MB"


_PASTE_BURST_CHAR_GAP_SECONDS = 0.03
"""Maximum time between chars to treat input as a paste-like burst."""

_PASTE_BURST_FLUSH_DELAY_SECONDS = 0.08
"""Idle timeout before flushing buffered burst text."""

_PASTE_BURST_START_CHARS = {"'", '"'}
"""Characters that can start dropped-path payloads."""

_BACKSLASH_ENTER_GAP_SECONDS = 0.15
"""Maximum gap between a `\\` key and a following `enter` key to treat the
pair as a terminal-emitted shift+enter sequence.

Some terminals (e.g. VSCode's built-in terminal) send a literal backslash
followed by enter when the user presses shift+enter.  The gap is
generous (150 ms) because the terminal emits both characters nearly
simultaneously; a human deliberately typing `\\` then pressing Enter would
have a much larger gap."""

if TYPE_CHECKING:
    from rich.text import Text
    from textual import events
    from textual.app import ComposeResult
    from textual.events import Click
    from textual.timer import Timer

    from soothe_cli.tui.input import MediaTracker, ParsedPastedPathPayload


class CompletionOption(Static):
    """A clickable completion option in the autocomplete popup."""

    DEFAULT_CSS = """
    CompletionOption {
        height: 1;
        padding: 0 1;
    }

    CompletionOption:hover {
        background: $surface-lighten-1;
    }

    CompletionOption.completion-option-selected {
        background: $primary;
        color: $background;
        text-style: bold;
    }

    CompletionOption.completion-option-selected:hover {
        background: $primary-lighten-1;
    }
    """

    class Clicked(Message):
        """Message sent when a completion option is clicked."""

        def __init__(self, index: int) -> None:
            """Initialize with the clicked option index."""
            super().__init__()
            self.index = index

    def __init__(
        self,
        label: str,
        description: str,
        index: int,
        is_selected: bool = False,
        **kwargs: Any,
    ) -> None:
        """Initialize the completion option.

        Args:
        label: The main label text (e.g., command name or file path)
        description: Secondary description text
        index: Index of this option in the suggestions list
        is_selected: Whether this option is currently selected
        **kwargs: Additional arguments for parent
        """
        super().__init__(**kwargs)
        self._label = label
        self._description = description
        self._index = index
        self._is_selected = is_selected

    def on_mount(self) -> None:
        """Set up the option display on mount."""
        self._update_display()

    def _update_display(self) -> None:
        """Update the display text and styling."""
        display_label = self._label.removeprefix("/")
        if self._description:
            content = Content.from_markup(
                "[bold]$label[/bold]  [dim]$desc[/dim]",
                label=display_label,
                desc=self._description,
            )
        else:
            content = Content.from_markup("[bold]$label[/bold]", label=display_label)

        self.update(content)

        if self._is_selected:
            self.add_class("completion-option-selected")
        else:
            self.remove_class("completion-option-selected")

    def set_selected(self, *, selected: bool) -> None:
        """Update the selected state of this option."""
        if self._is_selected != selected:
            self._is_selected = selected
            self._update_display()

    def set_content(self, label: str, description: str, index: int, *, is_selected: bool) -> None:
        """Replace label, description, index, and selection in-place."""
        self._label = label
        self._description = description
        self._index = index
        self._is_selected = is_selected
        self._update_display()

    def on_click(self, event: Click) -> None:
        """Handle click on this option."""
        event.stop()
        self.post_message(self.Clicked(self._index))


class CompletionPopup(VerticalScroll):
    """Popup widget that displays completion suggestions as clickable options."""

    DEFAULT_CSS = """
    CompletionPopup {
        display: none;
        height: auto;
        max-height: 12;
    }
    """

    class OptionClicked(Message):
        """Message sent when a completion option is clicked."""

        def __init__(self, index: int) -> None:
            """Initialize with the clicked option index."""
            super().__init__()
            self.index = index

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the completion popup."""
        super().__init__(**kwargs)
        self.can_focus = False
        self._options: list[CompletionOption] = []
        self._selected_index = 0
        self._pending_suggestions: list[tuple[str, str]] = []
        self._pending_selected: int = 0
        self._rebuild_generation: int = 0

    def update_suggestions(self, suggestions: list[tuple[str, str]], selected_index: int) -> None:
        """Update the popup with new suggestions."""
        if not suggestions:
            self.hide()
            return

        self._selected_index = selected_index
        self._pending_suggestions = suggestions
        self._pending_selected = selected_index
        # Increment generation so stale callbacks from prior calls are skipped.
        self._rebuild_generation += 1
        gen = self._rebuild_generation
        # show() deferred to _rebuild_options to avoid a flash of stale content.
        self.call_after_refresh(lambda: self._rebuild_options(gen))

    async def _rebuild_options(self, generation: int) -> None:
        """Rebuild option widgets from pending suggestions.

        Reuses existing DOM nodes where possible to avoid flicker from
        a full teardown/mount cycle while the popup is visible.

        Args:
        generation: Caller's generation counter; skipped if superseded.
        """
        if generation != self._rebuild_generation:
            return

        suggestions = self._pending_suggestions
        selected_index = self._pending_selected

        if not suggestions:
            self.hide()
            return

        existing = len(self._options)
        needed = len(suggestions)

        # Update existing widgets in-place
        for i in range(min(existing, needed)):
            label, desc = suggestions[i]
            self._options[i].set_content(label, desc, i, is_selected=(i == selected_index))

        # DOM mutations: trim extras / mount new widgets
        try:
            if existing > needed:
                for option in self._options[needed:]:
                    await option.remove()
                del self._options[needed:]

            if needed > existing:
                new_widgets: list[CompletionOption] = []
                for idx in range(existing, needed):
                    label, desc = suggestions[idx]
                    option = CompletionOption(
                        label=label,
                        description=desc,
                        index=idx,
                        is_selected=(idx == selected_index),
                    )
                    new_widgets.append(option)
                self._options.extend(new_widgets)
                await self.mount(*new_widgets)
        except Exception:
            logger.exception("Failed to rebuild completion popup; hiding to recover")
            self._options = []
            with contextlib.suppress(Exception):
                await self.remove_children()
            self.hide()
            return

        self.show()

        if 0 <= selected_index < len(self._options):
            self._options[selected_index].scroll_visible()

    def update_selection(self, selected_index: int) -> None:
        """Update which option is selected without rebuilding the list."""
        # Keep pending state in sync so an in-flight _rebuild_options uses
        # the latest selection.
        self._pending_selected = selected_index

        if self._selected_index == selected_index:
            return

        # Deselect previous
        if 0 <= self._selected_index < len(self._options):
            self._options[self._selected_index].set_selected(selected=False)

        # Select new
        self._selected_index = selected_index
        if 0 <= selected_index < len(self._options):
            self._options[selected_index].set_selected(selected=True)
            self._options[selected_index].scroll_visible()

    def on_completion_option_clicked(self, event: CompletionOption.Clicked) -> None:
        """Handle click on a completion option."""
        event.stop()
        self.post_message(self.OptionClicked(event.index))

    def hide(self) -> None:
        """Hide the popup."""
        self._pending_suggestions = []
        self._rebuild_generation += 1  # Cancel any in-flight rebuild
        self.styles.display = "none"  # type: ignore[assignment]  # Textual accepts string display values at runtime

    def show(self) -> None:
        """Show the popup."""
        self.styles.display = "block"


class ChatTextArea(TextArea):
    """TextArea subclass with custom key handling for chat input."""

    BINDINGS: ClassVar[list[Binding]] = [
        Binding(
            "shift+enter,alt+enter,ctrl+enter,ctrl+j",
            "insert_newline",
            "New Line",
            show=False,
            priority=True,
        ),
        Binding(
            "ctrl+v,super+v",
            "clipboard_paste",
            "Paste from clipboard",
            show=False,
            priority=True,
        ),
    ]
    """Key bindings for the chat text area.

    These are the single source of truth for shortcut keys. `_NEWLINE_KEYS`
    is derived from this list so that `_on_key` stays in sync automatically.
    """

    _NEWLINE_KEYS: ClassVar[frozenset[str]] = frozenset(
        key for b in BINDINGS if b.action == "insert_newline" for key in b.key.split(",")
    )
    """Flattened set of keys that insert a newline, derived from `BINDINGS`."""

    _skip_history_change_events: int
    """Counter incremented before a history-driven text replacement so the
    resulting `TextArea.Changed` event (which fires on the next message-loop
    iteration) can be suppressed.  `ChatInput.on_text_area_changed` decrements
    the counter.
    """

    _in_history: bool
    """Persistent flag that stays `True` while the user is browsing history.

    Relaxes cursor-boundary checks so Up/Down work from either end of
    the text.

    Reset to `False` when navigating past the newest entry, submitting,
    or clearing.
    """

    class Submitted(Message):
        """Message sent when text is submitted."""

        def __init__(self, value: str) -> None:
            """Initialize with submitted value."""
            self.value = value
            super().__init__()

    class HistoryPrevious(Message):
        """Request previous history entry."""

        def __init__(self, current_text: str) -> None:
            """Initialize with current text for saving."""
            self.current_text = current_text
            super().__init__()

    class HistoryNext(Message):
        """Request next history entry."""

    class PastedPaths(Message):
        """Message sent when paste payload resolves to file paths."""

        def __init__(self, raw_text: str, paths: list[Path]) -> None:
            """Initialize with raw pasted text and parsed file paths."""
            self.raw_text = raw_text
            self.paths = paths
            super().__init__()

    class PastedLongText(Message):
        """Message sent when a large paste should display abbreviated in the input."""

        def __init__(self, full_text: str) -> None:
            """Initialize with the full pasted payload (used on submit)."""
            self.full_text = full_text
            super().__init__()

    class ClipboardPaste(Message):
        """Request pasting the OS clipboard into the input.

        Images are attached as placeholders first; when the clipboard holds
        no image, its plain text is pasted instead. On macOS every terminal
        intercepts Cmd+V as its own paste action, and an image-only clipboard
        produces no paste payload, so the key event never reaches the TUI —
        Ctrl+V (and super+v on terminals configured to forward it via the
        kitty keyboard protocol) is the only reachable trigger.
        """

        def __init__(self, *, notify_if_empty: bool = True, fallback_to_text: bool = False) -> None:
            """Initialize clipboard paste request.

            Args:
            notify_if_empty: Whether to toast when the clipboard is empty.
            fallback_to_text: Whether to paste clipboard text when no image
                is found. Key-binding requests enable this; empty bracketed
                pastes (image-only clipboards) do not, to avoid re-pasting.
            """
            self.notify_if_empty = notify_if_empty
            self.fallback_to_text = fallback_to_text
            super().__init__()

    class Typing(Message):
        """Posted when the user presses a printable key or backspace.

        Relayed by `ChatInput` as `ChatInput.Typing` for the app to track
        typing activity.
        """

    def action_clipboard_paste(self) -> None:
        """Handle Ctrl+V by pasting OS clipboard images or text."""
        self.post_message(self.ClipboardPaste(notify_if_empty=True, fallback_to_text=True))

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the chat text area."""
        super().__init__(**kwargs)
        self._skip_history_change_events = 0
        self._in_history = False
        self._completion_active = False
        self._command_highlight = False
        # Buffer quote-prefixed high-frequency key bursts from terminals that
        # emulate paste via rapid key events instead of dispatching a paste
        # event.
        self._paste_burst_buffer = ""
        self._paste_burst_last_char_time: float | None = None
        self._paste_burst_timer: Timer | None = None
        # See _BACKSLASH_ENTER_GAP_SECONDS for context.
        self._backslash_pending_time: float | None = None

    def scroll_cursor_visible(self, center: bool = False, animate: bool = False) -> Offset:
        """Scroll to make the cursor visible, guarding against cursor/document desync.

        Textual's `WrappedDocument.location_to_offset` has an off-by-one in its
        line-index clamp (`len(...)` instead of `len(...) - 1`). When a reactive
        watcher (e.g. `_watch_show_vertical_scrollbar`) fires between a document
        replacement and cursor update, the stale cursor location triggers a
        `ValueError`. Guard here since `scroll_cursor_visible` is the sole
        caller of `_recompute_cursor_offset`.

        Args:
        center: Whether the cursor should be scrolled to the center.
        animate: Whether to animate while scrolling.

        Returns:
        The scroll offset applied, or `Offset(0, 0)` on desync.
        """
        try:
            return super().scroll_cursor_visible(center=center, animate=animate)
        except ValueError:  # WrappedDocument.get_offsets off-by-one clamp in location_to_offset
            logger.warning(
                "Cursor/document desync in scroll_cursor_visible (cursor=%s, doc_lines=%d); skipping scroll",
                self.cursor_location,
                self.document.line_count,
            )
            return Offset(0, 0)

    def set_app_focus(self, *, has_focus: bool) -> None:
        """Set whether the app should show the cursor as active.

        Args:
            has_focus: Whether the app input should be focused.

        Focus moves through the app's focus coordinator (weakest CHAT_INPUT
        authority), so a docked approval card — which holds focus
        until answered (autofocus contract) — blocks cursor
        reactivation (turn teardown, shell cleanup) from stealing it back.
        """
        self._backslash_pending_time = None
        if has_focus and not self.has_focus:
            self.request_input_focus(reason="cursor reactivation")

    def request_input_focus(self, *, reason: str = "") -> bool:
        """Ask the focus coordinator to move keyboard focus to this area.

        Returns True when the area holds focus (immediately or the request
        was accepted for convergence) and False when the request was dropped
        by a stronger pending request or protected region. Without a
        coordinator (bare harnesses) falls back to a direct focus.
        """
        coordinator = getattr(self.app, "_focus_coordinator", None)
        if coordinator is None:
            self.focus()
            return True
        return coordinator.request_focus(
            self, FocusPriority.CHAT_INPUT, reason=reason or "chat input"
        )

    def set_completion_active(self, *, active: bool) -> None:
        """Set whether completion suggestions are visible."""
        self._completion_active = active

    def set_command_highlight(self, *, active: bool) -> None:
        """Set whether the leading command token should be color-highlighted.

        Args:
        active: Whether the input is in command mode.
        """
        if self._command_highlight == active:
            return
        self._command_highlight = active
        # Mode changes can happen without a text edit (e.g. backspace at
        # offset 0 exits command mode), so repaint explicitly.
        self.refresh()

    def get_line(self, line_index: int) -> Text:
        """Return the styled line, coloring the command token in command mode.

        Args:
        line_index: The index of the line.

        Returns:
        A `rich.Text` object for the requested line.
        """
        line = super().get_line(line_index)
        if line_index != 0 or not self._command_highlight:
            return line
        start, end = command_token_span(line.plain)
        if end > start:
            colors = theme.get_theme_colors(self)
            line.stylize(f"bold {colors.mode_command}", start, end)
        return line

    def action_insert_newline(self) -> None:
        """Insert a newline character."""
        self.insert("\n")

    def insert(self, text: str) -> None:
        """Insert text, abbreviating large paste payloads in the display only."""
        if text and should_abbreviate_pasted_input(text):
            self.post_message(self.PastedLongText(text))
            return
        super().insert(text)

    def _cancel_paste_burst_timer(self) -> None:
        """Cancel any scheduled paste-burst flush timer."""
        if self._paste_burst_timer is None:
            return
        self._paste_burst_timer.stop()
        self._paste_burst_timer = None

    def _schedule_paste_burst_flush(self) -> None:
        """Schedule idle-time flush for buffered paste-burst text."""
        self._cancel_paste_burst_timer()
        self._paste_burst_timer = self.set_timer(
            _PASTE_BURST_FLUSH_DELAY_SECONDS, self._flush_paste_burst
        )

    def _start_paste_burst(self, char: str, now: float) -> None:
        """Start buffering a paste-like keystroke burst."""
        self._paste_burst_buffer = char
        self._paste_burst_last_char_time = now
        self._schedule_paste_burst_flush()

    def _append_paste_burst(self, text: str, now: float) -> None:
        """Append text to an active paste-burst buffer."""
        if not self._paste_burst_buffer:
            self._start_paste_burst(text, now)
            return
        self._paste_burst_buffer += text
        self._paste_burst_last_char_time = now
        self._schedule_paste_burst_flush()

    def _should_start_paste_burst(self, char: str) -> bool:
        """Return whether a keypress should start paste-burst buffering.

        Restricting to quote-prefixed input at an empty cursor reduces false
        positives for normal typing and slash-command entry.
        """
        if char not in _PASTE_BURST_START_CHARS:
            return False
        if self.text or not self.selection.is_empty:
            return False
        row, col = self.cursor_location
        return row == 0 and col == 0

    async def _flush_paste_burst(self) -> None:
        """Flush buffered burst text through dropped-path parsing.

        When parsing fails, the buffered text is inserted unchanged so regular
        typing behavior is preserved.
        """
        payload = self._paste_burst_buffer
        self._paste_burst_buffer = ""
        self._paste_burst_last_char_time = None
        self._cancel_paste_burst_timer()
        if not payload:
            return

        from soothe_cli.tui.input import parse_pasted_path_payload

        try:
            parsed = await asyncio.to_thread(parse_pasted_path_payload, payload)
        except Exception:  # noqa: BLE001  # Treat thread failure as non-path text
            parsed = None
        if parsed is not None:
            self.post_message(self.PastedPaths(payload, parsed.paths))
            return

        if should_abbreviate_pasted_input(payload):
            self.post_message(self.PastedLongText(payload))
            return

        self.insert(payload)

    def _delete_preceding_backslash(self) -> bool:
        """Delete the backslash character immediately before the cursor.

        Caller must ensure a backslash is expected at this position. The
        method verifies the character before deleting it.

        Returns:
        `True` if a backslash was found and deleted, `False` otherwise.
        """
        row, col = self.cursor_location
        if col > 0:
            start = (row, col - 1)
            if self.document.get_text_range(start, self.cursor_location) == "\\":
                self.delete(start, self.cursor_location)
                return True
        elif row > 0:
            prev_line = self.document.get_line(row - 1)
            start = (row - 1, len(prev_line) - 1)
            end = (row - 1, len(prev_line))
            if self.document.get_text_range(start, end) == "\\":
                self.delete(start, self.cursor_location)
                return True
        return False

    async def _on_key(self, event: events.Key) -> None:
        """Handle key events."""
        # VS Code 1.110 incorrectly sends space as a CSI u escape code
        # (`\x1b[32u`) instead of a plain ` ` character.  Textual parses
        # this as Key(key='space', character=None, is_printable=False), so
        # the TextArea never inserts the space.  Per the kitty keyboard
        # protocol spec, keys that generate text (like space) should NOT
        # use CSI u encoding — VS Code is the outlier here.
        #
        # This workaround should be safe to keep indefinitely: once VS Code or
        # Textual fixes the issue upstream, `character` will be `' '` and
        # this branch simply won't match.
        #
        # Upstream: https://github.com/Textualize/textual/issues/6408
        if event.key == "space" and event.character is None:
            event.prevent_default()
            event.stop()
            self.insert(" ")
            self.post_message(self.Typing())
            return

        now = time.monotonic()

        # Signal typing activity for printable keys and backspace so the app
        # can defer approval widgets while the user is actively editing.
        if event.is_printable or event.key == "backspace":
            self.post_message(self.Typing())

        if self._paste_burst_buffer:
            if event.key == "enter":
                self._append_paste_burst("\n", now)
                event.prevent_default()
                event.stop()
                return

            if event.is_printable and event.character is not None:
                last_time = self._paste_burst_last_char_time
                if last_time is not None and (now - last_time) <= _PASTE_BURST_CHAR_GAP_SECONDS:
                    self._append_paste_burst(event.character, now)
                    event.prevent_default()
                    event.stop()
                    return

            await self._flush_paste_burst()

        if (
            event.is_printable
            and event.character is not None
            and self._should_start_paste_burst(event.character)
        ):
            self._start_paste_burst(event.character, now)
            event.prevent_default()
            event.stop()
            return

        # Some terminals (e.g. VSCode built-in) send a literal backslash
        # followed by enter for shift+enter.  When enter arrives shortly
        # after a backslash, delete the backslash and insert a newline.
        if (
            event.key == "enter"
            and not self._completion_active
            and self._backslash_pending_time is not None
            and (now - self._backslash_pending_time) <= _BACKSLASH_ENTER_GAP_SECONDS
        ):
            self._backslash_pending_time = None
            if self._delete_preceding_backslash():
                event.prevent_default()
                event.stop()
                self.insert("\n")
                return
        self._backslash_pending_time = None

        if event.key == "backslash" and event.character == "\\":
            self._backslash_pending_time = now

        # Modifier+Enter inserts newline — keys derived from BINDINGS.
        # ctrl+j covers terminals that cannot report modifier+Enter as a
        # distinct sequence (legacy Shift+Enter bytes are identical to plain
        # Enter and would submit); Ctrl+J always sends a bare LF.
        if event.key in self._NEWLINE_KEYS:
            event.prevent_default()
            event.stop()
            self.insert("\n")
            return

        if event.key == "backspace" and self._delete_image_placeholder(backwards=True):
            event.prevent_default()
            event.stop()
            return

        if event.key == "delete" and self._delete_image_placeholder(backwards=False):
            event.prevent_default()
            event.stop()
            return

        # If completion is active, let parent handle navigation keys
        if self._completion_active and event.key in {"up", "down", "tab", "enter"}:
            # Prevent TextArea's default behavior (e.g., Enter inserting newline)
            # but let event bubble to ChatInput for completion handling
            event.prevent_default()
            return

        # Plain Enter submits
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            value = self.text.strip()
            if not value:
                trigger = getattr(self.app, "run_queued_goal_now_from_enter", None)
                if callable(trigger):
                    try:
                        if bool(trigger()):
                            return
                    except Exception:  # noqa: BLE001
                        logger.debug(
                            "Queued-goal Enter shortcut failed; keeping empty-enter noop",
                            exc_info=True,
                        )
            if value:
                self.post_message(self.Submitted(value))
            return

        # Up on empty input can pull the latest queued goal back for editing.
        if event.key == "up" and not self.text:
            trigger_edit = getattr(self.app, "edit_queued_goal_from_up", None)
            if callable(trigger_edit):
                try:
                    if bool(trigger_edit()):
                        event.prevent_default()
                        event.stop()
                        return
                except Exception:  # noqa: BLE001
                    logger.debug("Queued-goal edit shortcut failed", exc_info=True)

        # Up/Down arrow: only navigate history at input boundaries.
        # Up requires cursor at position (0, 0); Down requires cursor at
        # the very end.  When already browsing history, either boundary
        # allows navigation in both directions.
        if event.key in {"up", "down"}:
            row, col = self.cursor_location
            text = self.text
            lines = text.split("\n")
            last_row = len(lines) - 1
            at_start = row == 0 and col == 0
            at_end = row == last_row and col == len(lines[last_row])
            navigate = (event.key == "up" and (at_start or (self._in_history and at_end))) or (
                event.key == "down" and (at_end or (self._in_history and at_start))
            )

            if navigate:
                event.prevent_default()
                event.stop()
                if event.key == "up":
                    self.post_message(self.HistoryPrevious(self.text))
                else:
                    self.post_message(self.HistoryNext())
                return

        await super()._on_key(event)

    def _delete_image_placeholder(self, *, backwards: bool) -> bool:
        """Delete a full image placeholder token in one keypress.

        Args:
        backwards: Whether the delete action is backwards (`backspace`) or
        forwards (`delete`).

        Returns:
        `True` when a placeholder token was deleted.
        """
        if not self.text or not self.selection.is_empty:
            return False

        cursor_offset = self.document.get_index_from_location(self.cursor_location)  # type: ignore[attr-defined]  # Document has this method; DocumentBase stub is narrower
        span = self._find_image_placeholder_span(cursor_offset, backwards=backwards)
        if span is None:
            return False

        start, end = span
        start_location = self.document.get_location_from_index(start)  # type: ignore[attr-defined]  # Document has this method; DocumentBase stub is narrower
        end_location = self.document.get_location_from_index(end)  # type: ignore[attr-defined]
        self.delete(start_location, end_location)
        self.move_cursor(start_location)
        return True

    def _find_image_placeholder_span(
        self, cursor_offset: int, *, backwards: bool
    ) -> tuple[int, int] | None:
        """Return placeholder span to delete for current cursor and key direction.

        Args:
        cursor_offset: Character offset of the cursor from the start of text.
        backwards: Whether the delete action is backwards (backspace) or
        forwards (delete).
        """
        text = self.text
        # Check both image and video placeholders
        for pattern in (IMAGE_PLACEHOLDER_PATTERN, VIDEO_PLACEHOLDER_PATTERN):
            for match in pattern.finditer(text):
                start, end = match.span()
                if backwards:
                    # Cursor is inside token or right after a trailing space inserted
                    # with the token.
                    if start < cursor_offset <= end:
                        return start, end
                    if cursor_offset > 0:
                        previous_index = cursor_offset - 1
                        if (
                            previous_index < len(text)
                            and previous_index == end
                            and text[previous_index].isspace()
                        ):
                            return start, cursor_offset
                elif start <= cursor_offset < end:
                    return start, end
        return None

    async def _on_paste(self, event: events.Paste) -> None:
        """Handle paste events and detect dragged file paths."""
        self._backslash_pending_time = None
        if self._paste_burst_buffer:
            await self._flush_paste_burst()

        # Image-only clipboards often yield an empty bracketed-paste payload.
        # Try the OS clipboard image path before falling through to text insert.
        if not event.text.strip():
            event.prevent_default()
            event.stop()
            self.post_message(self.ClipboardPaste(notify_if_empty=False))
            return

        from soothe_cli.tui.input import parse_pasted_path_payload

        try:
            parsed = await asyncio.to_thread(parse_pasted_path_payload, event.text)
        except Exception:  # noqa: BLE001  # Treat thread failure as non-path text
            parsed = None
        if parsed is None:
            if should_abbreviate_pasted_input(event.text):
                event.prevent_default()
                event.stop()
                self.post_message(self.PastedLongText(event.text))
                return
            # Don't call super() here — Textual's MRO dispatch already calls
            # TextArea._on_paste after this handler returns. Calling super()
            # would insert the text a second time, duplicating the paste.
            return

        event.prevent_default()
        event.stop()
        self.post_message(self.PastedPaths(event.text, parsed.paths))

    def set_text_from_history(self, text: str) -> None:
        """Set text from history navigation."""
        self._paste_burst_buffer = ""
        self._paste_burst_last_char_time = None
        self._cancel_paste_burst_timer()
        self._backslash_pending_time = None
        self._skip_history_change_events += 1
        self.text = text
        # Move cursor to end
        lines = text.split("\n")
        last_row = len(lines) - 1
        last_col = len(lines[last_row])
        self.move_cursor((last_row, last_col))

    def clear_text(self) -> None:
        """Clear the text area."""
        self._in_history = False
        # Increment (not reset) so any pending Changed event from a prior
        # set_text_from_history is still suppressed, plus one for the
        # self.text = "" assignment below.
        self._skip_history_change_events += 1
        self._paste_burst_buffer = ""
        self._paste_burst_last_char_time = None
        self._cancel_paste_burst_timer()
        self._backslash_pending_time = None
        self.text = ""
        self.move_cursor((0, 0))


class _CompletionViewAdapter:
    """Translate completion-space replacements to text-area coordinates."""

    def __init__(self, chat_input: ChatInput) -> None:
        """Initialize adapter with its owning `ChatInput`."""
        self._chat_input = chat_input

    def render_completion_suggestions(
        self, suggestions: list[tuple[str, str]], selected_index: int
    ) -> None:
        """Delegate suggestion rendering to `ChatInput`."""
        self._chat_input.render_completion_suggestions(suggestions, selected_index)

    def clear_completion_suggestions(self) -> None:
        """Delegate completion clearing to `ChatInput`."""
        self._chat_input.clear_completion_suggestions()

    def replace_completion_range(self, start: int, end: int, replacement: str) -> None:
        """Map completion indices to text-area indices before replacing text."""
        self._chat_input.replace_completion_range(
            self._chat_input._completion_index_to_text_index(start),
            self._chat_input._completion_index_to_text_index(end),
            replacement,
        )


class ChatInput(Vertical):
    """Chat input widget with prompt, multi-line text, autocomplete, and history.

    Features:
    - Multi-line input with TextArea
    - Enter to submit, modifier key for newlines (see `config.newline_shortcut`)
    - Up/Down arrows for command history at input boundaries (start/end of text)
    - Autocomplete for @ (files) and / (commands)
    """

    _PATH_INDICATOR_CHARS: ClassVar[frozenset[str]] = frozenset("/\\~")
    """Characters that indicate text might be a file path.

    Used by `_is_dropped_path_payload` as a fast-path guard to skip
    filesystem I/O when text cannot possibly be a path.
    """

    DEFAULT_CSS = """
    ChatInput {
        height: auto;
        min-height: 3;
        max-height: 25;
        padding: 0;
        background: $surface;
        border: solid $primary;
    }

    ChatInput.mode-shell {
        border: solid $mode-bash;
    }

    ChatInput.mode-command {
        border: solid $mode-command;
    }

    ChatInput .input-row {
        height: auto;
        width: 100%;
    }

    ChatInput .input-prompt {
        width: 3;
        height: 1;
        padding: 0 1;
        color: $primary;
        text-style: bold;
    }

    ChatInput.mode-shell .input-prompt {
        color: $mode-bash;
    }

    ChatInput.mode-command .input-prompt {
        color: $mode-command;
    }

    ChatInput ChatTextArea {
        width: 1fr;
        height: auto;
        min-height: 1;
        max-height: 8;
        border: none;
        background: transparent;
        padding: 0;
    }

    ChatInput ChatTextArea:focus {
        border: none;
    }
    """
    """Border and prompt glyph change color per mode for immediate visual feedback."""

    class Submitted(Message):
        """Message sent when input is submitted."""

        def __init__(self, value: str, mode: str = "normal") -> None:
            """Initialize with value and mode."""
            super().__init__()
            self.value = value
            self.mode = mode

    class ModeChanged(Message):
        """Message sent when input mode changes."""

        def __init__(self, mode: str) -> None:
            """Initialize with new mode."""
            super().__init__()
            self.mode = mode

    class Typing(Message):
        """Posted when the user presses a printable key or backspace in the input.

        The app uses this to delay approval widgets while the user is actively
        typing, preventing accidental key presses (e.g. `y`, `n`) from
        triggering approval decisions.
        """

    mode: reactive[str] = reactive("normal")

    def scroll_visible(self, animate: bool = True, **_kwargs: Any) -> None:  # noqa: ARG002
        """No-op: bottom chrome is Screen-docked above the status bar.

        The default `Widget.scroll_visible` scrolls the Screen to reveal this
        widget. When the input (or plan panel + input) is taller than the
        viewport, that Screen scroll clips `#thinking-status` above the
        chat box. Cursor visibility inside the text area still uses
        `ChatTextArea.scroll_cursor_visible`.
        """
        return

    def __init__(
        self,
        cwd: str | Path | None = None,
        history_file: Path | None = None,
        image_tracker: MediaTracker | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the chat input widget.

        Args:
        cwd: Current working directory for file completion
        history_file: Path to history file (default: ~/SOOTHE_HOME/history.jsonl)
        image_tracker: Optional tracker for attached images
        **kwargs: Additional arguments for parent
        """
        super().__init__(**kwargs)
        self._cwd = Path(cwd) if cwd else Path.cwd()
        self._image_tracker = image_tracker
        self._text_area: ChatTextArea | None = None
        self._popup: CompletionPopup | None = None
        self._completion_manager: MultiCompletionManager | None = None
        self._completion_view: _CompletionViewAdapter | None = None
        self._slash_controller: SlashCommandController | None = None

        # Guard flag: set True before programmatically stripping the mode
        # prefix character so the resulting text-change event does not
        # re-evaluate mode.
        self._stripping_prefix = False

        # When the user submits, we clear the text area which fires a
        # text-change event. Without this guard the tracker would see the
        # now-empty text, assume all media were deleted, and discard them
        # before the app has a chance to send them. Each submit bumps the
        # counter by one; the next text-change event decrements it and
        # skips the sync.
        self._skip_media_sync_events = 0

        # Number of virtual prefix characters currently injected for
        # completion controller calls (0 for normal, 1 for shell/command).
        self._completion_prefix_len = 0

        # Guard flag: set while replacing a dropped path payload with an
        # inline image placeholder so the resulting change event doesn't
        # immediately recurse into the same replacement path.
        self._applying_inline_path_replacement = False

        # Abbreviated paste tokens -> full payloads. Display shows the token;
        # submit substitutes the full text. A map (not a single buffer) so
        # edits around the token don't lose the payload.
        self._pending_paste_texts: dict[str, str] = {}
        self._setting_abbreviated_display = False
        self._paste_abbrev_counter = 0

        # Track current suggestions for click handling
        self._current_suggestions: list[tuple[str, str]] = []
        self._current_selected_index = 0

        # Set up history manager
        if history_file is None:
            history_file = _default_history_path()
        self._history = HistoryManager(history_file)

    def compose(self) -> ComposeResult:  # noqa: PLR6301  # Textual widget method convention
        """Compose the chat input layout.

        Yields:
        Widgets for the input row and completion popup.
        """
        newline_hint = f"{newline_shortcut()} for new line · {paste_image_shortcut()} paste image"
        yield CompletionPopup(id="completion-popup")

        with Horizontal(classes="input-row"):
            yield Static(">", classes="input-prompt", id="prompt")
            yield ChatTextArea(id="chat-input", placeholder=newline_hint)

    def on_mount(self) -> None:
        """Initialize components after mount."""
        if is_ascii_mode():
            colors = theme.get_theme_colors(self)
            self.styles.border = ("ascii", colors.primary)

        self._text_area = self.query_one("#chat-input", ChatTextArea)
        self._popup = self.query_one("#completion-popup", CompletionPopup)

        # Both controllers implement the CompletionController protocol but have
        # different concrete types; the list-item warning is a false positive.
        self._completion_view = _CompletionViewAdapter(self)
        self._file_controller = FuzzyFileController(self._completion_view, cwd=self._cwd)
        self._slash_controller = SlashCommandController(SLASH_COMMANDS, self._completion_view)
        self._completion_manager = MultiCompletionManager(
            [
                self._slash_controller,
                self._file_controller,
            ]  # type: ignore[list-item]  # Controller types are compatible at runtime
        )

        self.run_worker(
            self._file_controller.warm_cache(),
            exclusive=False,
            exit_on_error=False,
        )
        self._text_area.focus()

    def update_slash_commands(self, commands: list[tuple[str, str, str]]) -> None:
        """Update the slash command controller's command list.

        Called by the app after discovering skills to merge static
        commands with dynamic `/skill:` entries.

        Args:
        commands: Full list of `(command, description, hidden_keywords)` tuples.
        """
        if self._slash_controller:
            self._slash_controller.update_commands(commands)
        else:
            logger.warning(
                "Cannot update slash commands: controller not initialized (widget not yet mounted)"
            )

    async def on_text_area_changed(self, event: TextArea.Changed) -> None:
        """Detect input mode and update completions."""
        text = event.text_area.text
        self._sync_media_tracker_to_text(text)

        # History handlers explicitly decide mode and stripped display text.
        # Skip mode detection here so recalled entries don't inherit stale mode.
        if self._text_area and self._text_area._skip_history_change_events > 0:
            self._text_area._skip_history_change_events -= 1
            if self._completion_manager:
                self._completion_manager.reset()
            self.scroll_visible()
            return
        if self._text_area and self._text_area._skip_history_change_events < 0:
            logger.warning(
                "_skip_history_change_events is negative (%d); resetting to 0",
                self._text_area._skip_history_change_events,
            )
            self._text_area._skip_history_change_events = 0

        if self._applying_inline_path_replacement:
            self._applying_inline_path_replacement = False
        elif self._apply_inline_dropped_path_replacement(text):
            return

        if self._setting_abbreviated_display:
            self._setting_abbreviated_display = False
            self.scroll_visible()
            return

        # Checked after the guards above so we skip the (potentially slow)
        # filesystem lookup when the text change came from history navigation
        # or prefix stripping, which never need path detection.
        is_path_payload = self._is_dropped_path_payload(text)

        # Yield to the event loop so pending key events are not starved
        # when the path check above did filesystem I/O.
        if is_path_payload:
            await asyncio.sleep(0)

        # Guard: skip mode re-detection after we programmatically stripped
        # a prefix character.
        if self._stripping_prefix:
            self._stripping_prefix = False
        elif text and text[0] in PREFIX_TO_MODE:
            if text[0] == "/" and is_path_payload:
                # Absolute dropped paths stay normal input, not slash-command mode.
                if self.mode != "normal":
                    self.mode = "normal"
            else:
                # Detected a mode-trigger prefix (e.g. "!" or "/").
                # Strip it unconditionally -- even when already in the correct
                # mode -- because completion controllers may write replacement
                # text that re-includes the trigger character.  The
                # _stripping_prefix guard prevents the resulting change event
                # from looping back here.
                detected = PREFIX_TO_MODE[text[0]]
                if self.mode != detected:
                    self.mode = detected
                self._strip_mode_prefix()
                # Fall through to update completion suggestions in the same
                # refresh cycle as the mode/glyph change rather than waiting
                # for the next text-change event caused by the prefix strip.
                # Note: the strip's text-change event will also call
                # on_text_changed (idempotently) since _stripping_prefix only
                # skips mode detection, not the completion block below.
        # Update completion suggestions using completion-space text/cursor.
        if self._completion_manager and self._text_area:
            if is_path_payload:
                self._completion_manager.reset()
            else:
                vtext, vcursor = self._completion_text_and_cursor()
                self._completion_manager.on_text_changed(vtext, vcursor)

        # Scroll input into view when content changes (handles text wrap)
        self.scroll_visible()

    @staticmethod
    def _parse_dropped_path_payload(
        text: str, *, allow_leading_path: bool = False
    ) -> ParsedPastedPathPayload | None:
        """Parse dropped-path payload text through a single parser entrypoint.

        Returns:
        Parsed payload details, otherwise `None`.
        """
        from soothe_cli.tui.input import parse_pasted_path_payload

        return parse_pasted_path_payload(text, allow_leading_path=allow_leading_path)

    def _parse_dropped_path_payload_with_command_recovery(
        self, text: str, *, allow_leading_path: bool = False
    ) -> tuple[str, ParsedPastedPathPayload | None]:
        """Parse payload and recover stripped leading slash in command mode.

        Args:
        text: Input text to parse.
        allow_leading_path: Whether to parse leading path + suffix payloads.

        Returns:
        Tuple of `(candidate_text, parsed_payload)`.
        """
        candidate = text
        parsed = self._parse_dropped_path_payload(text, allow_leading_path=allow_leading_path)
        if parsed is not None:
            return candidate, parsed

        if self.mode != "command":
            return candidate, None

        prefixed = f"/{text.lstrip('/')}"
        parsed = self._parse_dropped_path_payload(prefixed, allow_leading_path=allow_leading_path)
        if parsed is None:
            return candidate, None

        logger.debug("Recovering stripped absolute path; resetting mode from 'command' to 'normal'")
        self.mode = "normal"
        return prefixed, parsed

    def _extract_leading_dropped_path_with_command_recovery(
        self, text: str
    ) -> tuple[str, tuple[Path, int] | None]:
        """Extract a leading dropped-path token with command-mode recovery.

        Args:
        text: Input text to parse.

        Returns:
        Tuple of `(candidate_text, leading_match)`, where `leading_match` is
        `(path, token_end)` when extraction succeeds, otherwise `None`.
        """
        from soothe_cli.tui.input import extract_leading_pasted_file_path

        leading_match = extract_leading_pasted_file_path(text)
        candidate = text
        if leading_match is not None:
            return candidate, leading_match

        if self.mode != "command":
            return candidate, None

        prefixed = f"/{text.lstrip('/')}"
        leading_match = extract_leading_pasted_file_path(prefixed)
        if leading_match is None:
            return candidate, None

        logger.debug(
            "Recovering stripped absolute leading path; resetting mode from 'command' to 'normal'"
        )
        self.mode = "normal"
        return prefixed, leading_match

    @staticmethod
    def _is_existing_path_payload(text: str) -> bool:
        """Return whether text is a dropped-path payload for existing files."""
        if len(text) < 2:  # noqa: PLR2004  # Need at least '/' + one char
            return False
        # Short texts without path-like prefixes are never valid payloads.
        # Avoids stat(2) calls for slash-command fragments like "/h" or "/he".
        if len(text) < 3 and not text.startswith(("'", '"', "~/")):  # noqa: PLR2004
            return False
        from soothe_cli.tui.input import parse_pasted_path_payload

        return parse_pasted_path_payload(text, allow_leading_path=True) is not None

    def _is_dropped_path_payload(self, text: str) -> bool:
        """Return whether current text looks like a dropped file-path payload."""
        if not text or len(text) < 2:
            return False
        # Fast path: skip filesystem I/O when text has no path indicators.
        # Dropped paths always contain at least one of: / (POSIX), \ (Windows),
        # ~ (home), or a quote prefix ('/path' or "/path").  Plain prose and
        # slash-command text (e.g. "/help") without path separators never
        # triggers dropped-path parsing.
        if (
            not text.startswith(("'", '"'))
            and not text.startswith("file://")
            and not any(c in self._PATH_INDICATOR_CHARS for c in text)
        ):
            return False
        if self._is_existing_path_payload(text):
            return True
        if self.mode == "command":
            candidate = f"/{text.lstrip('/')}"
            return self._is_existing_path_payload(candidate)
        return False

    def _strip_mode_prefix(self) -> None:
        """Remove the first character (mode trigger) from the text area.

        Sets the `_stripping_prefix` guard so the resulting text-change event is
        not misinterpreted as new input.
        """
        if not self._text_area:
            return
        if self._stripping_prefix:
            logger.warning(
                "Previous _stripping_prefix guard was never cleared; "
                "resetting. This may indicate a missed text-change event."
            )
        text = self._text_area.text
        if not text:
            return
        row, col = self._text_area.cursor_location
        self._stripping_prefix = True
        self._text_area.text = text[1:]
        if row == 0 and col > 0:
            col -= 1
        self._text_area.move_cursor((row, col))

    def _completion_text_and_cursor(self) -> tuple[str, int]:
        """Return controller-facing text/cursor in completion space.

        Also updates `_completion_prefix_len` so that subsequent calls to
        `_completion_index_to_text_index` use the matching offset.
        """
        if not self._text_area:
            self._completion_prefix_len = 0
            return "", 0

        text = self._text_area.text
        cursor = self._get_cursor_offset()
        prefix = MODE_PREFIXES.get(self.mode, "")
        self._completion_prefix_len = len(prefix)

        if prefix:
            return prefix + text, cursor + len(prefix)
        return text, cursor

    def _completion_index_to_text_index(self, index: int) -> int:
        """Translate completion-space index into text-area index.

        Args:
        index: Cursor/index position in completion space.

        Returns:
        Clamped index in text-area space.
        """
        if not self._text_area:
            return 0

        mapped = index - self._completion_prefix_len
        text_len = len(self._text_area.text)
        # Completion-space positions inside the stripped mode prefix map to the
        # text-area start by design; only positions past the end are anomalous.
        if mapped > text_len:
            logger.warning(
                "Completion index %d mapped to %d, outside [0, %d]; clamping (prefix_len=%d, mode=%s)",
                index,
                mapped,
                text_len,
                self._completion_prefix_len,
                self.mode,
            )
        return max(0, min(mapped, text_len))

    def _resolve_submit_text(self, display_value: str) -> str:
        """Return text to submit, expanding abbreviated paste tokens to full text.

        Args:
        display_value: Stripped text currently shown in the input widget.

        Returns:
        Text with each intact `[Pasted text #N]` token replaced by its
        full payload. Edits around the tokens are preserved; a token that
        the user modified or removed no longer expands.
        """
        if self._pending_paste_texts:
            resolved = display_value
            for token, full_text in self._pending_paste_texts.items():
                resolved = resolved.replace(token, full_text)
            self._pending_paste_texts = {}
            return resolved.strip()
        return display_value

    def _apply_abbreviated_paste_display(self, pasted_text: str) -> None:
        """Show abbreviated preview while retaining full post-paste text for submit."""
        if not self._text_area:
            return
        text_area = self._text_area
        cursor = self._get_cursor_offset()
        replace_start = cursor
        replace_end = cursor

        selection = text_area.selection
        if not selection.is_empty and selection.end is not None:
            try:
                start = text_area.document.get_index_from_location(selection.start)  # type: ignore[attr-defined]  # Document has this method; DocumentBase stub is narrower
                end = text_area.document.get_index_from_location(selection.end)  # type: ignore[attr-defined]
                replace_start = start
                replace_end = end
            except (AttributeError, ValueError):
                logger.debug(
                    "Failed to map selection to document offsets for abbreviated paste; "
                    "falling back to cursor insertion",
                    exc_info=True,
                )

        self._paste_abbrev_counter += 1
        preview_token = abbreviate_pasted_input_display(
            pasted_text,
            paste_index=self._paste_abbrev_counter,
        )
        self._pending_paste_texts[preview_token] = pasted_text
        self._setting_abbreviated_display = True
        preview = compose_paste_into_input(
            text_area.text,
            preview_token,
            replace_start=replace_start,
            replace_end=replace_end,
        )
        text_area.text = preview
        lines = preview.split("\n")
        text_area.move_cursor((len(lines) - 1, len(lines[-1])))

    def _submit_value(self, value: str) -> None:
        """Prepend mode prefix, save to history, post message, and reset input.

        This is the single path for all submission flows so the prefix-prepend +
        history + post + clear + mode-reset logic stays in one place.

        Args:
        value: The stripped text to submit (without mode prefix).
        """
        value = self._resolve_submit_text(value)
        if not value:
            return

        if self._completion_manager:
            self._completion_manager.reset()

        value = self._replace_submitted_paths_with_images(value)
        value = self._strip_stale_media_placeholders(value)

        # Prepend mode prefix so the app layer receives the original trigger
        # form (e.g. "!ls", "/help"). The value may already contain the prefix
        # when a completion controller wrote it back into the text area before
        # the strip handler ran.
        prefix = MODE_PREFIXES.get(self.mode, "")
        if prefix and not value.startswith(prefix):
            value = prefix + value

        self._history.add(value)
        self.post_message(self.Submitted(value, self.mode))

        if self._text_area:
            # Preserve submission-time attachments until adapter consumes them.
            self._skip_media_sync_events += 1
            self._pending_paste_texts = {}
            self._paste_abbrev_counter = 0
            self._text_area.clear_text()
        self.mode = "normal"

    def _sync_media_tracker_to_text(self, text: str) -> None:
        """Keep tracked media aligned with placeholder tokens in input text.

        Args:
        text: Current text in the input area.
        """
        if not self._image_tracker:
            return
        if self._skip_media_sync_events:
            if self._skip_media_sync_events < 0:
                logger.warning(
                    "_skip_media_sync_events is negative (%d); resetting to 0",
                    self._skip_media_sync_events,
                )
                self._skip_media_sync_events = 0
            else:
                self._skip_media_sync_events -= 1
            return
        self._image_tracker.sync_to_text(text)

    def on_chat_text_area_typing(
        self,
        event: ChatTextArea.Typing,  # noqa: ARG002  # Textual event handler signature
    ) -> None:
        """Relay typing activity to the app as `ChatInput.Typing`."""
        self.post_message(self.Typing())

    def on_chat_text_area_submitted(self, event: ChatTextArea.Submitted) -> None:
        """Handle text submission.

        Always posts the Submitted event - the app layer decides whether to
        process immediately or queue based on agent status.
        """
        self._submit_value(event.value)

    def on_chat_text_area_history_previous(self, event: ChatTextArea.HistoryPrevious) -> None:
        """Handle history previous request."""
        entry = self._history.get_previous(event.current_text, query=event.current_text)
        if entry is not None and self._text_area:
            mode, display_text = self._history_entry_mode_and_text(entry)
            self.mode = mode
            self._text_area.set_text_from_history(display_text)
        # No-match path: don't reset the counter — a pending Changed event
        # from a prior set_text_from_history call may still be in flight.
        # Keep text area's _in_history in sync with the history manager.
        if self._text_area:
            self._text_area._in_history = self._history.in_history

    def on_chat_text_area_history_next(
        self,
        event: ChatTextArea.HistoryNext,  # noqa: ARG002  # Textual event handler signature
    ) -> None:
        """Handle history next request."""
        entry = self._history.get_next()
        if entry is not None and self._text_area:
            mode, display_text = self._history_entry_mode_and_text(entry)
            self.mode = mode
            self._text_area.set_text_from_history(display_text)
        # No-match path: don't reset the counter — a pending Changed event
        # from a prior set_text_from_history call may still be in flight.
        # Keep text area's _in_history in sync with the history manager.
        # When the user presses Down past the newest entry, get_next()
        # resets navigation internally, so in_history becomes False.
        if self._text_area:
            self._text_area._in_history = self._history.in_history

    def on_chat_text_area_pasted_paths(self, event: ChatTextArea.PastedPaths) -> None:
        """Handle paste payloads that resolve to dropped file paths."""
        if not self._text_area:
            return

        self._insert_pasted_paths(event.raw_text, event.paths)

    def on_chat_text_area_pasted_long_text(self, event: ChatTextArea.PastedLongText) -> None:
        """Handle large paste payloads with abbreviated on-screen preview."""
        self._apply_abbreviated_paste_display(event.full_text)

    async def on_chat_text_area_clipboard_paste(self, event: ChatTextArea.ClipboardPaste) -> None:
        """Paste OS clipboard images, falling back to text for key-driven pastes."""
        attached = await self.attach_clipboard_images(notify_if_empty=False)
        if attached:
            return

        if event.fallback_to_text and self._text_area:
            from textual.events import Paste

            from soothe_cli.display.media_utils import get_text_from_clipboard

            text = await asyncio.to_thread(get_text_from_clipboard)
            if text:
                self._text_area.post_message(Paste(text))
                return

        if event.notify_if_empty:
            message = (
                "Clipboard has no image or text"
                if event.fallback_to_text
                else "No image in clipboard"
            )
            self.app.notify(
                message,
                severity="warning",
                timeout=4,
                markup=False,
            )

    async def attach_clipboard_images(self, *, notify_if_empty: bool = True) -> bool:
        """Attach images from the OS clipboard as `[image N]` placeholders.

        Multi-image clipboards (e.g. Finder multi-file copy) attach one
        placeholder per image, capped at `MAX_IMAGES_PER_MESSAGE` per message.

        Args:
        notify_if_empty: Whether to show a toast when no image is found.

        Returns:
        `True` when at least one placeholder was inserted, else `False`.
        """
        if not self._text_area:
            return False
        if not self._image_tracker:
            if notify_if_empty:
                self.app.notify(
                    "Image attachments are unavailable",
                    severity="warning",
                    timeout=4,
                    markup=False,
                )
            return False

        from soothe_cli.display.media_utils import (
            MAX_IMAGES_PER_MESSAGE,
            get_images_from_clipboard,
        )

        try:
            media_list = await asyncio.to_thread(get_images_from_clipboard)
        except Exception:  # noqa: BLE001  # Clipboard failures must not crash the TUI
            logger.debug("Clipboard image attach failed", exc_info=True)
            media_list = []

        if media_list:
            logger.info(
                "Clipboard attach: %d image(s) (%s)",
                len(media_list),
                ", ".join(f"{m.format}, ~{_media_size_label(m)}" for m in media_list),
            )
        else:
            logger.info("Clipboard attach: no image found in OS clipboard")

        if not media_list:
            if notify_if_empty:
                self.app.notify(
                    "No image in clipboard",
                    severity="warning",
                    timeout=4,
                    markup=False,
                )
            return False

        room = MAX_IMAGES_PER_MESSAGE - len(self._image_tracker.images)
        attachable = media_list[: max(room, 0)]
        skipped = media_list[len(attachable) :]
        if skipped:
            logger.info(
                "Clipboard attach: skipped %d image(s) over the %d-per-message limit",
                len(skipped),
                MAX_IMAGES_PER_MESSAGE,
            )
            self.app.notify(
                f"Image limit reached ({MAX_IMAGES_PER_MESSAGE} per message); "
                f"skipped {len(skipped)} clipboard image(s)",
                severity="warning",
                timeout=5,
                markup=False,
            )
        if not attachable:
            return False

        placeholders = [
            self._image_tracker.add_media(media, "image", source_name="clipboard")
            for media in attachable
        ]
        self._text_area.insert(f"{' '.join(placeholders)} ")
        return True

    def attachment_summary_lines(self) -> list[str]:
        """Return one human-readable line per media item attached to the input.

        Returns:
        Lines like `[image 1: photo.jpg] (png, ~1.2 MB)`; empty when nothing
        is attached.
        """
        if not self._image_tracker:
            return []
        lines = [
            f"{image.placeholder} ({image.format}, ~{_media_size_label(image)})"
            for image in self._image_tracker.get_images()
        ]
        lines.extend(
            f"{video.placeholder} ({video.format}, ~{_media_size_label(video)})"
            for video in self._image_tracker.get_videos()
        )
        return lines

    def clear_attachments(self) -> int:
        """Remove every attached media item and its placeholder from the input.

        Returns:
        Number of removed media items.
        """
        if not self._image_tracker or not self._text_area:
            return 0
        removed = len(self._image_tracker.images) + len(self._image_tracker.videos)
        self._image_tracker.clear()
        text = self._text_area.text
        for pattern in (IMAGE_PLACEHOLDER_PATTERN, VIDEO_PLACEHOLDER_PATTERN):
            text = pattern.sub("", text)
        text = "\n".join(
            re.sub(r"  +", " ", re.sub(r"[ \t]+", " ", line)).strip(" \t")
            for line in text.split("\n")
        )
        self._text_area.load_text(text)
        logger.info("Cleared %d attached media item(s) from the input", removed)
        return removed

    def handle_external_paste(self, pasted: str) -> bool:
        """Handle paste text from app-level routing when input is not focused.

        When the text area is mounted, the paste is always consumed: file paths
        are attached as images, and plain text is inserted directly.

        Args:
        pasted: Raw pasted text payload.

        Returns:
        `True` when the text area is mounted and the paste was inserted,
        `False` if the widget is not yet composed.
        """
        if not self._text_area:
            return False

        if not pasted.strip():
            self._text_area.post_message(ChatTextArea.ClipboardPaste(notify_if_empty=False))
            self._text_area.focus()
            return True

        parsed = self._parse_dropped_path_payload(pasted)
        if parsed is None:
            if should_abbreviate_pasted_input(pasted):
                self._apply_abbreviated_paste_display(pasted)
            else:
                self._text_area.insert(pasted)
        else:
            self._insert_pasted_paths(pasted, parsed.paths)

        self._text_area.focus()
        return True

    def _apply_inline_dropped_path_replacement(self, text: str) -> bool:
        """Replace full dropped-path payload text with image placeholders.

        Some terminals insert drag-and-drop payloads as plain text rather than
        dispatching a dedicated paste event. When the current text resolves to
        one or more file paths and at least one path is an image, rewrite the
        text inline to `[image N]` placeholders.

        Args:
        text: Current text area content.

        Returns:
        `True` if text was rewritten inline, otherwise `False`.
        """
        if not self._text_area:
            return False

        parsed = self._parse_dropped_path_payload(text)
        if parsed is None:
            return False

        replacement, attached = self._build_path_replacement(
            text, parsed.paths, add_trailing_space=True
        )
        if not attached or replacement == text:
            return False

        self._applying_inline_path_replacement = True
        self._text_area.text = replacement
        lines = replacement.split("\n")
        self._text_area.move_cursor((len(lines) - 1, len(lines[-1])))
        return True

    def _insert_pasted_paths(self, raw_text: str, paths: list[Path]) -> None:
        """Insert pasted path payload, attaching images when possible.

        Args:
        raw_text: Original paste payload text.
        paths: Resolved file paths parsed from the payload.
        """
        if not self._text_area:
            return
        replacement, attached = self._build_path_replacement(
            raw_text, paths, add_trailing_space=True
        )
        if attached:
            self._text_area.insert(replacement)
            return
        self._text_area.insert(raw_text)

    def _build_path_replacement(
        self,
        raw_text: str,
        paths: list[Path],
        *,
        add_trailing_space: bool,
    ) -> tuple[str, bool]:
        """Build replacement text for dropped paths and attach any images.

        Args:
        raw_text: Original paste payload text.
        paths: Resolved file paths parsed from the payload.
        add_trailing_space: Whether to append a trailing space after the
        last token when paths are separated by spaces.

        Returns:
        Tuple of `(replacement, attached)` where `attached` indicates whether
        at least one media attachment (image or video) was created.
        """
        if not self._image_tracker:
            return raw_text, False

        from soothe_cli.display.media_utils import (
            IMAGE_EXTENSIONS,
            MAX_IMAGES_PER_MESSAGE,
            MAX_MEDIA_BYTES,
            VIDEO_EXTENSIONS,
            ImageData,
            get_media_from_path,
        )

        parts: list[str] = []
        attached = False
        image_room = MAX_IMAGES_PER_MESSAGE - len(self._image_tracker.images)
        skipped_for_limit = 0
        for path in paths:
            media = get_media_from_path(path)
            if media is not None:
                kind = "image" if isinstance(media, ImageData) else "video"
                if kind == "image" and image_room <= 0:
                    # Keep the path as plain text so the daemon-side limit is
                    # never exceeded while the file reference stays visible.
                    skipped_for_limit += 1
                    parts.append(str(path))
                    continue
                if kind == "image":
                    image_room -= 1
                source_name = Path(str(path)).name
                logger.info(
                    "Path attach: %s (%s, ~%s)", source_name, kind, _media_size_label(media)
                )
                parts.append(self._image_tracker.add_media(media, kind, source_name=source_name))
                attached = True
                continue

            # Check if it looked like media but failed validation
            suffix = path.suffix.lower()
            if suffix in IMAGE_EXTENSIONS or suffix in VIDEO_EXTENSIONS:
                label = "Video" if suffix in VIDEO_EXTENSIONS else "Image"
                try:
                    size = path.stat().st_size
                    if size > MAX_MEDIA_BYTES:
                        msg = (
                            f"{label} too large: {path.name} "
                            f"({size // (1024 * 1024)} MB, max "
                            f"{MAX_MEDIA_BYTES // (1024 * 1024)} MB)"
                        )
                    else:
                        msg = f"Could not attach {label.lower()}: {path.name}"
                except OSError as exc:
                    logger.debug("Failed to stat media file %s: %s", path, exc)
                    msg = f"Could not attach {label.lower()}: {path.name}"
                self.app.notify(msg, severity="warning", timeout=5, markup=False)

            # Not a supported media file, keep as path
            logger.debug("Could not load media from dropped path: %s", path)
            parts.append(str(path))

        if skipped_for_limit:
            logger.info(
                "Path attach: skipped %d file(s) over the %d-per-message image limit",
                skipped_for_limit,
                MAX_IMAGES_PER_MESSAGE,
            )
            self.app.notify(
                f"Image limit reached ({MAX_IMAGES_PER_MESSAGE} per message); "
                f"{skipped_for_limit} file(s) kept as path text",
                severity="warning",
                timeout=5,
                markup=False,
            )

        if not attached:
            return raw_text, False

        separator = "\n" if "\n" in raw_text else " "
        replacement = separator.join(parts)
        if separator == " " and add_trailing_space:
            replacement += " "
        return replacement, True

    def _replace_submitted_paths_with_images(self, value: str) -> str:
        """Replace dropped-path payloads in submitted text with image placeholders.

        Handles both full-path payloads and leading-path-with-suffix payloads
        (for example, `'<path>' what is this?`). When command mode previously
        stripped a leading slash, this method also retries with the slash
        restored before giving up.

        Args:
        value: Stripped submitted text (without mode prefix).

        Returns:
        Submitted text with image placeholders when attachment succeeded.
        """
        candidate, parsed = self._parse_dropped_path_payload_with_command_recovery(
            value, allow_leading_path=True
        )
        if parsed is None:
            return value

        if parsed.token_end is None:
            replacement, attached = self._build_path_replacement(
                candidate, parsed.paths, add_trailing_space=False
            )
            if attached:
                return replacement.strip()
            # Even when full-payload parsing resolves, still retry explicit
            # leading-token extraction before giving up.
            candidate, leading_match = self._extract_leading_dropped_path_with_command_recovery(
                value
            )
            if leading_match is None:
                return value
            leading_path, token_end = leading_match
        else:
            leading_path = parsed.paths[0]
            token_end = parsed.token_end

        replacement, attached = self._build_path_replacement(
            str(leading_path), [leading_path], add_trailing_space=False
        )
        if attached:
            suffix = candidate[token_end:].lstrip()
            if suffix:
                return f"{replacement.strip()} {suffix}".strip()
            return replacement.strip()
        return value

    def _strip_stale_media_placeholders(self, value: str) -> str:
        """Drop placeholder tokens whose media data is no longer tracked.

        History recall (Up + Enter) restores placeholder text but not the
        image bytes: `MediaTracker` is cleared once the original turn starts.
        Submitting such text would send phantom `[image N: file.jpg]` tokens
        to the agent, which then searches the workspace for files that were
        never on disk. Strip the stale tokens, notify the user, and let the
        remaining text through.

        Args:
        value: Stripped submitted text (after path replacement).

        Returns:
        Submitted text with stale placeholder tokens removed.
        """
        if not self._image_tracker:
            return value
        known = {img.placeholder for img in self._image_tracker.get_images()}
        known.update(video.placeholder for video in self._image_tracker.get_videos())
        stale: list[str] = []
        for pattern in (IMAGE_PLACEHOLDER_PATTERN, VIDEO_PLACEHOLDER_PATTERN):
            for match in pattern.finditer(value):
                token = match.group(0)
                if token not in known and token not in stale:
                    stale.append(token)
        if not stale:
            return value
        for token in stale:
            value = value.replace(token, " ")
        value = "\n".join(
            re.sub(r"  +", " ", re.sub(r"[ \t]+", " ", line)).strip(" \t")
            for line in value.splitlines()
        ).strip()
        logger.info(
            "Stale media placeholder(s) dropped on submit (no attachment data): %s",
            ", ".join(stale),
        )
        self.app.notify(
            "Image placeholders without attachment data were removed "
            "(attachments are not restored from history). "
            "Re-attach the files and send again.",
            severity="warning",
            timeout=6,
            markup=False,
        )
        return value

    @staticmethod
    def _history_entry_mode_and_text(entry: str) -> tuple[str, str]:
        """Return mode and stripped display text for a history entry.

        Args:
        entry: Raw entry value read from history storage.

        Returns:
        Tuple of `(mode, display_text)` where mode-trigger prefixes are
        removed from `display_text`.
        """
        for prefix, mode in PREFIX_TO_MODE.items():
            # Small dict; loop is fine. No need to over-engineer right now
            if entry.startswith(prefix):
                return mode, entry[len(prefix) :]
        return "normal", entry

    async def on_key(self, event: events.Key) -> None:
        """Handle key events for completion navigation."""
        if not self._completion_manager or not self._text_area:
            return

        # Backspace at cursor position 0 (or on empty input) exits the
        # current mode (e.g. command/shell).  When the cursor is at the very
        # start of the text area, backspace is a no-op for the underlying
        # widget, so without this guard the user would be stuck in the mode.
        if event.key == "backspace" and self.mode != "normal" and self._get_cursor_offset() == 0:
            # Defer the popup reset so it coalesces with the glyph update
            # that watch_mode schedules via call_after_refresh.
            def _deferred_reset() -> None:
                if self._completion_manager is not None:
                    self._completion_manager.reset()

            self.call_after_refresh(_deferred_reset)
            self.mode = "normal"
            event.prevent_default()
            event.stop()
            return

        text, cursor = self._completion_text_and_cursor()
        result = self._completion_manager.on_key(event, text, cursor)

        match result:
            case CompletionResult.HANDLED:
                event.prevent_default()
                event.stop()
            case CompletionResult.SUBMIT:
                event.prevent_default()
                event.stop()
                self._submit_value(self._text_area.text.strip())
            case CompletionResult.IGNORED if event.key == "enter":
                # Handle Enter when completion is not active (shell/normal modes)
                value = self._text_area.text.strip()
                if value:
                    event.prevent_default()
                    event.stop()
                    self._submit_value(value)

    def _get_cursor_offset(self) -> int:
        """Get the cursor offset as a single integer.

        Returns:
        Cursor position as character offset from start of text.
        """
        if not self._text_area:
            return 0

        text = self._text_area.text
        row, col = self._text_area.cursor_location

        if not text:
            return 0

        lines = text.split("\n")
        row = max(0, min(row, len(lines) - 1))
        col = max(0, col)

        offset = sum(len(lines[i]) + 1 for i in range(row))
        return offset + min(col, len(lines[row]))

    def watch_mode(self, mode: str) -> None:
        """Post mode changed message and update prompt indicator.

        The prompt glyph update is deferred via `call_after_refresh` so that
        callers which also schedule deferred work (e.g. the completion popup)
        can coalesce both visual changes into a single refresh.
        """
        glyph = MODE_DISPLAY_GLYPHS.get(mode)
        if not glyph and mode != "normal":
            logger.warning(
                "No display glyph for mode %r; falling back to '>'",
                mode,
            )

        def _apply() -> None:
            self.remove_class("mode-shell", "mode-command")
            if glyph:
                self.add_class(f"mode-{mode}")
            if self._text_area:
                self._text_area.set_command_highlight(active=mode == "command")
            try:
                prompt = self.query_one("#prompt", Static)
            except NoMatches:
                logger.warning("watch_mode._apply: #prompt widget not found")
                return
            prompt.update(glyph or ">")

        self.call_after_refresh(_apply)
        self.post_message(self.ModeChanged(mode))

    def focus_input(self) -> None:
        """Focus the input field."""
        if self._text_area:
            self._text_area.focus()

    def request_input_focus(self, *, reason: str = "") -> bool:
        """Coordinator-routed focus for the chat text area (CHAT_INPUT authority).

        Returns True when the text area holds focus (immediately or the
        request was accepted for convergence) and False when a stronger
        pending request or protected region dropped it.
        """
        if self._text_area is None:
            return False
        return self._text_area.request_input_focus(reason=reason)

    @property
    def value(self) -> str:
        """Get the current input value.

        Returns:
        Current text in the input field.
        """
        if self._text_area:
            return self._text_area.text
        return ""

    @value.setter
    def value(self, val: str) -> None:
        """Set the input value."""
        if self._text_area:
            self._text_area.text = val

    @property
    def input_widget(self) -> ChatTextArea | None:
        """Get the underlying TextArea widget.

        Returns:
        The ChatTextArea widget or None if not mounted.
        """
        return self._text_area

    def set_disabled(self, *, disabled: bool) -> None:
        """Enable or disable the input widget."""
        if self._text_area:
            self._text_area.disabled = disabled
            if disabled:
                self._text_area.blur()
                if self._completion_manager:
                    self._completion_manager.reset()

    def set_cursor_active(self, *, active: bool) -> None:
        """Toggle input focus state (e.g., unfocus while agent is working).

        Args:
        active: Whether the input should be focused and accepting input.
        """
        if self._text_area:
            self._text_area.set_app_focus(has_focus=active)

    def exit_mode(self) -> bool:
        """Exit the current input mode (command/shell) back to normal.

        Returns:
        True if mode was non-normal and has been reset.
        """
        if self.mode == "normal":
            return False
        self.mode = "normal"
        if self._completion_manager:
            self._completion_manager.reset()
        self.clear_completion_suggestions()
        return True

    def clear_input(self) -> None:
        """Clear pending text, completion UI, and input mode without submitting."""
        self.dismiss_completion()
        self.exit_mode()
        self._pending_paste_texts = {}
        self._paste_abbrev_counter = 0
        if self._text_area:
            self._text_area.clear_text()

    def dismiss_completion(self) -> bool:
        """Dismiss completion: clear view and reset controller state.

        Returns:
        True if completion was active and has been dismissed.
        """
        if not self._current_suggestions:
            return False
        if self._completion_manager:
            self._completion_manager.reset()
        # Always clear local state so the popup is hidden even if the
        # manager's active controller was already None (no-op reset).
        self.clear_completion_suggestions()
        return True

    # =========================================================================
    # CompletionView protocol implementation
    # =========================================================================

    def render_completion_suggestions(
        self, suggestions: list[tuple[str, str]], selected_index: int
    ) -> None:
        """Render completion suggestions in the popup."""
        prev_suggestions = self._current_suggestions
        self._current_suggestions = suggestions
        self._current_selected_index = selected_index

        if self._popup:
            # If only the selection changed (same items), skip full rebuild
            if suggestions == prev_suggestions:
                self._popup.update_selection(selected_index)
            else:
                self._popup.update_suggestions(suggestions, selected_index)
        # Tell TextArea that completion is active so it yields navigation keys
        if self._text_area:
            self._text_area.set_completion_active(active=bool(suggestions))

    def clear_completion_suggestions(self) -> None:
        """Clear/hide the completion popup."""
        self._current_suggestions = []
        self._current_selected_index = 0

        if self._popup:
            self._popup.hide()
        # Tell TextArea that completion is no longer active
        if self._text_area:
            self._text_area.set_completion_active(active=False)

    def on_completion_popup_option_clicked(self, event: CompletionPopup.OptionClicked) -> None:
        """Handle click on a completion option."""
        if not self._current_suggestions or not self._text_area:
            return

        index = event.index
        if index < 0 or index >= len(self._current_suggestions):
            return

        # Get the selected completion
        label, _ = self._current_suggestions[index]
        text = self._text_area.text
        cursor = self._get_cursor_offset()

        # Determine replacement range based on completion type.
        # Slash completions use completion-space coordinates and are translated
        # through the completion view adapter.
        if label.startswith("/"):
            if self._completion_view is None:
                logger.warning(
                    "Slash completion clicked but _completion_view is not "
                    "initialized; this indicates a widget lifecycle issue."
                )
                return
            _, virtual_cursor = self._completion_text_and_cursor()
            self._completion_view.replace_completion_range(0, virtual_cursor, label)
        elif label.startswith("@"):
            # File mention: replace from @ to cursor
            at_index = text[:cursor].rfind("@")
            if at_index >= 0:
                self.replace_completion_range(at_index, cursor, label)

        # Reset completion state
        if self._completion_manager:
            self._completion_manager.reset()

        # Re-focus the text input after click
        self._text_area.focus()

    def replace_completion_range(self, start: int, end: int, replacement: str) -> None:
        """Replace text in the input field."""
        if not self._text_area:
            return

        text = self._text_area.text

        start = max(0, min(start, len(text)))
        end = max(start, min(end, len(text)))

        prefix = text[:start]
        suffix = text[end:]

        # Add space after completion unless it's a directory path
        if replacement.endswith("/"):
            insertion = replacement
        else:
            insertion = replacement + " " if not suffix.startswith(" ") else replacement

        new_text = f"{prefix}{insertion}{suffix}"
        self._text_area.text = new_text

        # Calculate new cursor position and move cursor
        new_offset = start + len(insertion)
        lines = new_text.split("\n")
        remaining = new_offset
        for row, line in enumerate(lines):
            if remaining <= len(line):
                self._text_area.move_cursor((row, remaining))
                break
            remaining -= len(line) + 1
