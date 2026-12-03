"""Tests for the ask-answer follow-up bar (`ModeFollowUpBar`).

The bar is the client face of a parked goal follow-on handoff (unified
follow-on contract): confirming sends the ``loop_follow_on`` wire signal via
the app hooks and aligns the composer badge; Esc dismisses the handoff on
the daemon side too. Styled like the plan-review card: numbered option rows
with a ``❯`` keyboard highlight instead of buttons.

The turn-end mount decision lives in
``textual_adapter._follow_up_bar_due``: any interaction mode's completed
turn carrying a user-confirmed handoff mounts the bar (ask verdicts and
execute-origin clarification answers alike), so the adapter-level tests
exercise the decision across modes.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Static

from soothe_cli.tui.textual_adapter import (
    TextualUIAdapter,
    _follow_up_bar_due,
    _is_auto_follow_on,
)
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


# ---------------------------------------------------------------------------
# Turn-end mount decision (loop fc4b regression)
# ---------------------------------------------------------------------------


def _adapter(
    *,
    interaction_mode: str | None = "agent",
    pending_follow_on: dict[str, Any] | None = None,
    goal_completion_mounted: bool = True,
    clarification_pending: bool = False,
) -> TextualUIAdapter:
    adapter = TextualUIAdapter(MagicMock(), MagicMock())
    adapter.interaction_mode = interaction_mode
    adapter._pending_follow_on = pending_follow_on
    adapter._goal_completion_mounted_this_turn = goal_completion_mounted
    adapter._clarification_pending = clarification_pending
    return adapter


@pytest.mark.parametrize("interaction_mode", ["agent", "ask", "plan"])
def test_bar_due_for_parked_handoff_in_any_mode(interaction_mode: str) -> None:
    """A completed turn carrying a user-confirmed handoff mounts the bar.

    Loop fc4b regression: an agent-mode clarification answer ("Approve
    revised draft") parked a user-confirmed handoff, but the bar only
    mounted on ask-mode turns — the loop then went idle with no surface
    to confirm the follow-on.
    """
    adapter = _adapter(
        interaction_mode=interaction_mode,
        pending_follow_on=dict(_HANDOFF),
    )
    assert _follow_up_bar_due(adapter, skip_safety_net=False) is True


def test_bar_not_due_without_pending_handoff() -> None:
    adapter = _adapter(pending_follow_on=None)
    assert _follow_up_bar_due(adapter, skip_safety_net=False) is False


def test_bar_not_due_when_goal_completion_did_not_mount() -> None:
    adapter = _adapter(pending_follow_on=dict(_HANDOFF), goal_completion_mounted=False)
    assert _follow_up_bar_due(adapter, skip_safety_net=False) is False


def test_bar_not_due_while_clarification_holds_the_loop() -> None:
    adapter = _adapter(pending_follow_on=dict(_HANDOFF), clarification_pending=True)
    assert _follow_up_bar_due(adapter, skip_safety_net=False) is False


def test_bar_not_due_when_safety_net_skipped() -> None:
    adapter = _adapter(pending_follow_on=dict(_HANDOFF))
    assert _follow_up_bar_due(adapter, skip_safety_net=True) is False


# ---------------------------------------------------------------------------
# Auto vs user handoff classification
# ---------------------------------------------------------------------------


def test_auto_follow_on_enqueues_without_user_confirm() -> None:
    assert _is_auto_follow_on({"confirmation": "auto"}) is True
    assert _is_auto_follow_on({}) is True  # confirmation defaults to auto


def test_user_confirmed_follow_on_is_not_auto() -> None:
    assert _is_auto_follow_on({"confirmation": "user"}) is False


def test_missing_follow_on_is_not_auto() -> None:
    assert _is_auto_follow_on(None) is False
    assert _is_auto_follow_on("fol_123") is False
