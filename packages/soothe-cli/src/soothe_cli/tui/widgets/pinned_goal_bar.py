"""Pinned goal bar widget — keeps the latest user message visible at the top."""

from __future__ import annotations

from typing import Any

from textual.content import Content
from textual.widgets import Static

from soothe_cli.display import theme
from soothe_cli.settings import is_ascii_mode
from soothe_cli.tui.widgets.messages.user import build_user_message_parts

_MAX_WIDTH_FALLBACK = 80
"""Fallback terminal width when the app hasn't measured the viewport yet."""


class PinnedGoalBar(Static):
    """A docked bar that pins the latest user message at the top of the screen."""

    ALLOW_SELECT = True
    """Enable text selection for copy functionality."""

    DEFAULT_CSS = """
    PinnedGoalBar {
        height: auto;
        min-height: 0;
        padding: 0 1;
        background: $surface;
        border-bottom: solid $primary;
    }

    PinnedGoalBar.-ascii {
        border-bottom: ascii $primary;
    }
    """
    """Compact docked bar echoing the latest user message."""

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the pinned goal bar."""
        super().__init__(**kwargs)
        self._content: str = ""
        self._user_override: bool = False
        """When True, the user explicitly hid the bar; scroll-driven visibility is skipped."""

    def on_mount(self) -> None:
        """Add ASCII border class when in ASCII mode."""
        if is_ascii_mode():
            self.add_class("-ascii")

    def set_message(self, text: str) -> None:
        """Store the latest user message content and re-render.

        This does NOT change visibility — call `set_visible()` to show/hide
        the bar based on scroll position.

        Args:
        text: The user message content to pin.
        """
        self._content = text
        self.refresh()

    def set_visible(self, visible: bool) -> None:
        """Show or hide the bar based on scroll position.

        Respects the user override flag: if the user explicitly hid the bar
        via Ctrl+g, this is a no-op. If no content has been set yet, the bar
        stays hidden regardless.

        Args:
        visible: Whether the chat is scrolled away from the bottom.
        """
        if self._user_override or not self._content:
            return
        self.styles.display = "block" if visible else "none"

    def toggle_user_override(self) -> bool:
        """Toggle the user override flag.

        When enabling the override, the bar is hidden immediately. When
        disabling, the bar resumes scroll-driven visibility (the caller
        should re-evaluate scroll position and call `set_visible`).

        Returns:
        The new override state: `True` if the bar is now force-hidden.
        """
        self._user_override = not self._user_override
        if self._user_override:
            self.styles.display = "none"
        return self._user_override

    def render(self) -> Content:
        """Render the pinned user message in compact form.

        Returns:
        Styled `Content` with role indicator, mode prefix, highlighted
        mentions, and ellipsis truncation for long messages.
        """
        if not self._content:
            return Content("")

        colors = theme.get_theme_colors(self)
        parts = build_user_message_parts(self._content, colors, self)
        assembled = Content.assemble(*parts)
        return assembled.truncate(self._available_width(), ellipsis=True)

    def _available_width(self) -> int:
        """Return the available terminal width for the bar content.

        Accounts for the padding (0 1 = 2 columns).

        Returns:
        Column count available for text content.
        """
        try:
            size = self.size
            width = size.width if size.width > 0 else _MAX_WIDTH_FALLBACK
        except Exception:  # noqa: BLE001
            width = _MAX_WIDTH_FALLBACK
        return max(width - 2, 10)
