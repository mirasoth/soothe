"""Tests for the ask-answer follow-up bar (`ModeFollowUpBar`).

The bar is the client face of a parked goal follow-on handoff (unified
follow-on contract): confirming sends the ``loop_follow_on`` wire signal via
the app hooks and aligns the composer badge; Esc dismisses the handoff on
the daemon side too. Styled like the plan-review card: numbered option rows
with a ``❯`` keyboard highlight instead of buttons.
"""

from __future__ import annotations

from typing import Any

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Static

from soothe_cli.tui.widgets.messages.mode_followup_bar import ModeFollowUpBar

_PLAN_APPLY = ("plan", "Handoff confirmed — drafting a plan for review.")
_EXEC_APPLY = ("auto", "Handoff confirmed — executing in agent mode.")
_HANDOFF = {
    "follow_on_id": "fol_abc123",
    "kind": "exec",
    "goal_prompt": "do the thing",
    "confirmation": "user",
}


class _BarApp(App[Any]):
    """Minimal app exposing the hooks the bar's handlers call."""

    def __init__(self, *, follow_on: dict[str, Any] | None = None) -> None:
        super().__init__()
        self._follow_on = follow_on
        self.applied: list[tuple[str, str | None]] = []
        self.focused_input = False
        self.confirmed: list[tuple[dict[str, Any] | None, str]] = []
        self.dismissed: list[dict[str, Any] | None] = []

    def compose(self) -> ComposeResult:
        yield ModeFollowUpBar(follow_on=self._follow_on)

    def apply_composer_mode(self, mode: str, *, notify_message: str | None = None) -> None:
        self.applied.append((mode, notify_message))

    def focus_primary_input(self) -> None:
        self.focused_input = True

    async def confirm_pending_follow_on(
        self, follow_on: dict[str, Any] | None, *, as_mode: str = "agent"
    ) -> None:
        self.confirmed.append((follow_on, as_mode))

    async def dismiss_pending_follow_on(self, follow_on: dict[str, Any] | None = None) -> None:
        self.dismissed.append(follow_on)


@pytest.mark.asyncio
async def test_bar_composes_plan_and_execute_option_rows() -> None:
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test():
        bar = app.query_one(ModeFollowUpBar)
        row_ids = [row.id for row in bar.query(".mfb-option")]
        assert row_ids == ["mode-followup-plan", "mode-followup-exec"]
        # No buttons — options are Static rows, not Button widgets.
        assert len(bar.query("Button")) == 0


@pytest.mark.asyncio
async def test_click_plan_row_confirms_handoff_as_plan() -> None:
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        await pilot.click("#mode-followup-plan")
        await pilot.pause()
        assert app.applied == [_PLAN_APPLY]
        assert app.confirmed == [(_HANDOFF, "plan")]
        assert app.dismissed == []
        assert app.focused_input is True
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_click_exec_row_confirms_handoff_as_agent() -> None:
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        await pilot.click("#mode-followup-exec")
        await pilot.pause()
        assert app.applied == [_EXEC_APPLY]
        assert app.confirmed == [(_HANDOFF, "agent")]
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_keyboard_enter_applies_highlighted_option() -> None:
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        bar.focus()
        await pilot.pause()
        # Highlight starts on Draft a plan — Enter applies it.
        await pilot.press("enter")
        await pilot.pause()
        assert app.applied == [_PLAN_APPLY]
        assert app.confirmed == [(_HANDOFF, "plan")]
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_keyboard_down_then_enter_applies_execute() -> None:
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        bar.focus()
        await pilot.pause()
        await pilot.press("down")  # highlight Execute in agent mode
        await pilot.pause()
        row = bar.query_one("#mode-followup-exec", Static)
        assert "❯" in str(row.render())
        await pilot.press("enter")
        await pilot.pause()
        assert app.applied == [_EXEC_APPLY]
        assert app.confirmed == [(_HANDOFF, "agent")]
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_digit_keys_apply_the_numbered_option() -> None:
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        bar.focus()
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        assert app.applied == [_EXEC_APPLY]
        assert app.confirmed == [(_HANDOFF, "agent")]
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_escape_dismisses_the_parked_handoff() -> None:
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        bar.focus()
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app.applied == []
        assert app.confirmed == []
        assert app.dismissed == [_HANDOFF]
        assert app.focused_input is True
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_highlight_moves_with_arrow_keys() -> None:
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        bar.focus()
        await pilot.pause()
        plan_row = bar.query_one("#mode-followup-plan", Static)
        assert "❯" in str(plan_row.render())
        await pilot.press("down")
        await pilot.pause()
        assert "❯" not in str(plan_row.render())
        exec_row = bar.query_one("#mode-followup-exec", Static)
        assert "❯" in str(exec_row.render())
        await pilot.press("up")
        await pilot.pause()
        assert "❯" in str(plan_row.render())
