"""Mouse wheel scrolling speed for the TUI transcript."""

from __future__ import annotations

import pytest
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.events import MouseScrollDown, MouseScrollUp
from textual.widgets import Static

from soothe_cli.config import CLIConfig
from soothe_cli.tui.app import SootheApp

_WHEEL_STEP = 5.0
"""Terminal rows moved per wheel notch (Textual's default is 2)."""


class _WheelHarnessApp(App[None]):
    """Minimal scrollable app for wheel-step assertions."""

    def __init__(self, sensitivity: float = 2.0) -> None:
        super().__init__()
        self.scroll_sensitivity_y = sensitivity

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="chat"):
            for row in range(60):
                yield Static(f"line {row}", id=f"row-{row}")


def _wheel_event(
    cls: type[MouseScrollDown] | type[MouseScrollUp],
) -> MouseScrollDown | MouseScrollUp:
    """Build a wheel event aimed at the chat viewport."""
    return cls(None, x=5, y=5, delta_x=0, delta_y=0, button=0, shift=False, meta=False, ctrl=False)


@pytest.mark.asyncio
async def test_wheel_notch_moves_configured_step() -> None:
    """One wheel notch scrolls the transcript by the configured row step."""
    app = _WheelHarnessApp(sensitivity=_WHEEL_STEP)
    async with app.run_test() as pilot:
        chat = app.query_one("#chat", VerticalScroll)
        await pilot.pause()
        app.screen._forward_event(_wheel_event(MouseScrollDown))
        await pilot.pause()
        assert chat.scroll_y == _WHEEL_STEP
        app.screen._forward_event(_wheel_event(MouseScrollUp))
        await pilot.pause()
        assert chat.scroll_y == 0


def test_soothe_app_uses_faster_wheel_step() -> None:
    """SootheApp overrides Textual's slow 2-row wheel step."""
    app = SootheApp(daemon_config=CLIConfig())
    assert app.scroll_sensitivity_y == _WHEEL_STEP
