"""Tests for the StatusBar token display (always-visible, semantic format)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from textual.app import App, ComposeResult

from soothe_cli.tui.widgets.status import StatusBar


class _StatusBarApp(App[None]):
    """Minimal harness to mount a StatusBar for token rendering tests."""

    def get_css_variables(self) -> dict[str, str]:
        vars_ = super().get_css_variables()
        vars_.setdefault("mode-bash", "red")
        vars_.setdefault("mode-command", "blue")
        vars_.setdefault("mode-normal", "green")
        return vars_

    def compose(self) -> ComposeResult:
        yield StatusBar()


def _read_tokens_display(app: _StatusBarApp) -> str:
    """Read the rendered text from the tokens-display widget."""
    from textual.widgets import Static

    display = app.query_one("#tokens-display", Static)
    return str(display._Static__content)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_status_bar_tokens_always_visible_even_at_zero() -> None:
    """The accumulated loop total is always shown, even before any usage."""
    async with _StatusBarApp().run_test() as pilot:
        bar = pilot.app.query_one(StatusBar)
        bar.set_tokens(0)
        await pilot.pause()
        text = _read_tokens_display(pilot.app)
        assert text == "0 tokens"


@pytest.mark.asyncio
async def test_status_bar_tokens_uses_m_suffix_for_millions() -> None:
    """Values ≥ 1M render with M suffix, not as large K values (e.g. 3.8M not 3814.9K)."""
    async with _StatusBarApp().run_test() as pilot:
        bar = pilot.app.query_one(StatusBar)
        bar.set_tokens(3_814_900)
        await pilot.pause()
        text = _read_tokens_display(pilot.app)
        assert text == "3.8M tokens"
        assert "3814" not in text


@pytest.mark.asyncio
async def test_status_bar_tokens_uses_k_suffix_for_thousands() -> None:
    async with _StatusBarApp().run_test() as pilot:
        bar = pilot.app.query_one(StatusBar)
        bar.set_tokens(1250)
        await pilot.pause()
        text = _read_tokens_display(pilot.app)
        assert text == "1.2K tokens"


@pytest.mark.asyncio
async def test_status_bar_tokens_approximate_suffix() -> None:
    async with _StatusBarApp().run_test() as pilot:
        bar = pilot.app.query_one(StatusBar)
        bar.set_tokens(500, approximate=True)
        await pilot.pause()
        text = _read_tokens_display(pilot.app)
        assert text == "500+ tokens"
