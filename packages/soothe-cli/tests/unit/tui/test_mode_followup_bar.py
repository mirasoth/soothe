"""Tests for the follow-up bar (`ModeFollowUpBar`).

Covers the confirm/dismiss contract via the app hooks, the mount-site
keyboard focus routing (loop 6f79 regression: the bar was mounted unfocused,
so its key hints were dead), the mode-faithful default seeded from
`follow_on["origin_mode"]`, the transient (never persisted) store behavior,
the turn-end mount decision in `textual_adapter._follow_up_bar_due`, and the
supersession removal on organic input.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Input, Static

from soothe_cli.tui.app import SootheApp
from soothe_cli.tui.app._messages_mixin import _MessagesMixin
from soothe_cli.tui.focus import FocusCoordinator, FocusPriority
from soothe_cli.tui.textual_adapter import (
    TextualUIAdapter,
    _follow_up_bar_due,
    _is_auto_follow_on,
)
from soothe_cli.tui.widgets.message_store import MessageStore
from soothe_cli.tui.widgets.messages.app import AppMessage
from soothe_cli.tui.widgets.messages.mode_followup_bar import ModeFollowUpBar

_PLAN_APPLY = ("auto", "Handoff confirmed — drafting a plan for review.")
_EXEC_APPLY = ("auto", "Handoff confirmed — executing in agent mode.")
_HANDOFF = {
    "follow_on_id": "fol_abc123",
    "kind": "exec",
    "goal_prompt": "do the thing",
    "confirmation": "user",
}


class _BarApp(_MessagesMixin, App[Any]):
    """Minimal app exposing the hooks the bar's handlers call.

    Mirrors the real app's focus setup (chat input holds focus at turn end,
    `FocusCoordinator` arbitrates automatic moves) and carries
    `_MessagesMixin` so mixin-level helpers run as in the real app.
    """

    def __init__(self, *, follow_on: dict[str, Any] | None = None) -> None:
        super().__init__()
        self._follow_on = follow_on
        self._focus_coordinator = FocusCoordinator(self)
        self.applied: list[tuple[str, str | None]] = []
        self.focused_input = False
        self.confirmed: list[tuple[dict[str, Any] | None, str]] = []
        self.dismissed: list[dict[str, Any] | None] = []

    def compose(self) -> ComposeResult:
        yield Input(id="chat-input")
        yield ModeFollowUpBar(follow_on=self._follow_on)

    def apply_composer_mode(self, mode: str, *, notify_message: str | None = None) -> None:
        self.applied.append((mode, notify_message))

    def focus_primary_input(self) -> None:
        self.focused_input = True
        target = self.query_one("#chat-input", Input)
        self._focus_coordinator.request_focus(
            target,
            FocusPriority.CHAT_INPUT,
            reason="primary input",
        )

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


@pytest.mark.asyncio
async def test_claim_focus_drives_keyboard_without_click() -> None:
    """Loop 6f79 regression: the mounted bar answers ↑/↓/Enter unaided.

    Before the fix nothing routed focus to the bar, so its key hints were
    dead until the operator clicked the card.
    """
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.focused is not None and app.focused.id == "chat-input"
        bar = app.query_one(ModeFollowUpBar)
        bar.claim_keyboard_focus()
        await pilot.pause()
        assert app.focused is bar
        await pilot.press("down")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert app.confirmed == [(_HANDOFF, "agent")]
        assert app.applied == [_EXEC_APPLY]
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_claim_protects_decision_window_and_releases_on_apply() -> None:
    """The APPROVAL_HEAD claim blocks teardown refocus; apply releases it.

    The claim must be released before the post-decision chat-input refocus,
    or the still-active claim drops that weaker request and leaves the app
    without keyboard focus.
    """
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        bar.claim_keyboard_focus()
        await pilot.pause()
        coordinator = app._focus_coordinator
        chat_input = app.query_one("#chat-input", Input)
        assert (
            coordinator.request_focus(
                chat_input,
                FocusPriority.CHAT_INPUT,
                reason="turn teardown refocus",
            )
            is False
        )
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.query(ModeFollowUpBar)) == 0
        assert app.focused is chat_input
        assert app.focused_input is True


@pytest.mark.asyncio
async def test_escape_dismisses_via_claimed_focus() -> None:
    """Esc reaches the focused bar through the mount-site focus claim."""
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        bar.claim_keyboard_focus()
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app.dismissed == [_HANDOFF]
        assert app.confirmed == []
        assert app.focused is app.query_one("#chat-input", Input)


@pytest.mark.asyncio
async def test_agent_origin_handoff_defaults_to_agent_execution() -> None:
    """An agent-origin handoff never defaults to plan mode (loop 6f79)."""
    handoff = {**_HANDOFF, "origin_mode": "agent"}
    app = _BarApp(follow_on=handoff)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        # Exec row first and highlighted; plan demoted to secondary.
        assert [w.id for w in bar.query(".mfb-option")] == [
            "mode-followup-exec",
            "mode-followup-plan",
        ]
        exec_row = bar.query_one("#mode-followup-exec", Static)
        assert "❯" in str(exec_row.render())
        bar.claim_keyboard_focus()
        await pilot.pause()
        # Enter applies the highlighted agent continuation.
        await pilot.press("enter")
        await pilot.pause()
        assert app.confirmed == [(handoff, "agent")]
        assert app.applied == [_EXEC_APPLY]
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_ask_origin_handoff_keeps_the_plan_first_ladder() -> None:
    """Ask-origin keeps the designed ask → plan → execute default."""
    handoff = {**_HANDOFF, "origin_mode": "ask"}
    app = _BarApp(follow_on=handoff)
    async with app.run_test():
        bar = app.query_one(ModeFollowUpBar)
        assert [w.id for w in bar.query(".mfb-option")] == [
            "mode-followup-plan",
            "mode-followup-exec",
        ]
        plan_row = bar.query_one("#mode-followup-plan", Static)
        assert "❯" in str(plan_row.render())


@pytest.mark.asyncio
async def test_approved_plan_handoff_defaults_to_agent_execution() -> None:
    """A handoff carrying an approved plan artifact must not re-enter plan mode.

    Regression (loop c5a4): confirming a plan-origin handoff with the
    plan-first default re-planned an already-approved plan, which emitted
    another plan review and left the session stuck in plan mode.
    """
    handoff = {
        **_HANDOFF,
        "origin_mode": "plan",
        "plan_path": "/ws/.soothe/plans/demo.md",
    }
    app = _BarApp(follow_on=handoff)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        assert [w.id for w in bar.query(".mfb-option")] == [
            "mode-followup-exec",
            "mode-followup-plan",
        ]
        bar.claim_keyboard_focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert app.confirmed == [(handoff, "agent")]
        assert app.applied == [_EXEC_APPLY]


@pytest.mark.asyncio
async def test_plan_decision_does_not_stick_composer_in_plan_mode() -> None:
    """A one-off "Draft a plan" choice must not stick the sticky composer mode.

    The daemon owns the continuation turn's mode; flipping the composer to
    plan turned every later typed prompt into another plan-mode goal.
    """
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        await pilot.click("#mode-followup-plan")
        await pilot.pause()
        assert app.confirmed == [(_HANDOFF, "plan")]
        assert app.applied == [_PLAN_APPLY]
        assert all(mode == "auto" for mode, _ in app.applied)


@pytest.mark.asyncio
async def test_legacy_park_without_origin_mode_keeps_plan_first() -> None:
    """Parks minted before origin_mode existed render in today's order."""
    app = _BarApp(follow_on=dict(_HANDOFF))
    async with app.run_test():
        bar = app.query_one(ModeFollowUpBar)
        assert [w.id for w in bar.query(".mfb-option")] == [
            "mode-followup-plan",
            "mode-followup-exec",
        ]


@pytest.mark.asyncio
async def test_organic_input_supersedes_mounted_bar_without_dismiss() -> None:
    """An organic prompt removes the bar without firing its decision hooks."""
    app = _BarApp(follow_on=_HANDOFF)
    async with app.run_test() as pilot:
        bar = app.query_one(ModeFollowUpBar)
        bar.claim_keyboard_focus()
        await pilot.pause()
        await app._remove_mounted_follow_up_bars(reason="organic input")
        await pilot.pause()
        assert len(app.query(ModeFollowUpBar)) == 0
        assert app.confirmed == []
        assert app.dismissed == []
        # The focus claim died with the bar — a chat-input refocus lands.
        chat_input = app.query_one("#chat-input", Input)
        assert (
            app._focus_coordinator.request_focus(
                chat_input,
                FocusPriority.CHAT_INPUT,
                reason="post-supersession refocus",
            )
            is True
        )


@pytest.mark.asyncio
async def test_mount_does_not_persist_transient_bar_to_store() -> None:
    """Loop 6f79 regression: the bar never enters the message store.

    Before the fix each mount stored an "[Unknown widget: ModeFollowUpBar]"
    APP entry that re-hydrated as a junk transcript row.
    """
    app = object.__new__(SootheApp)
    app._message_store = MessageStore()
    app._prune_old_messages = AsyncMock()
    container = MagicMock()
    container.mount = AsyncMock()
    container.is_attached = True
    app.query_one = MagicMock(return_value=container)

    await app._mount_message(ModeFollowUpBar(follow_on=dict(_HANDOFF)))
    assert app._message_store.total_count == 0

    await app._mount_message(AppMessage("hello"))
    assert app._message_store.total_count == 1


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


# ---------------------------------------------------------------------------
# Confirmed handoff → daemon-owned turn attach
# ---------------------------------------------------------------------------


class _AttachBarApp(_BarApp):
    """Bar app whose confirm result and attach hook are observable."""

    def __init__(
        self,
        *,
        follow_on: dict[str, Any] | None = None,
        confirm_result: Any = None,
        confirm_raises: bool = False,
    ) -> None:
        super().__init__(follow_on=follow_on)
        self._confirm_result = confirm_result
        self._confirm_raises = confirm_raises
        self.events: list[str] = []
        self.attached: list[str | None] = []

    def apply_composer_mode(self, mode: str, *, notify_message: str | None = None) -> None:
        self.events.append("apply")
        super().apply_composer_mode(mode, notify_message=notify_message)

    async def confirm_pending_follow_on(
        self, follow_on: dict[str, Any] | None, *, as_mode: str = "agent"
    ) -> Any:
        self.events.append("confirm")
        self.confirmed.append((follow_on, as_mode))
        if self._confirm_raises:
            raise RuntimeError("wire down")
        return self._confirm_result

    async def attach_confirmed_follow_on_turn(self, *, as_mode: str | None = None) -> None:
        self.events.append("attach")
        self.attached.append(as_mode)


@pytest.mark.asyncio
async def test_confirmed_handoff_attaches_reader_to_daemon_turn() -> None:
    """A confirmed handoff must start the reader for the daemon-owned turn."""
    app = _AttachBarApp(follow_on=_HANDOFF, confirm_result=True)
    async with app.run_test() as pilot:
        await pilot.click("#mode-followup-plan")
        await pilot.pause()
        # Badge flips before the attach so the reader renders plan labels.
        assert app.events == ["confirm", "apply", "attach"]
        assert app.applied == [_PLAN_APPLY]
        # D10: the attach reader is labelled with the confirmed continuation
        # mode, not the sticky composer mode.
        assert app.attached == ["plan"]
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_confirmed_agent_handoff_attaches_as_agent() -> None:
    app = _AttachBarApp(follow_on=_HANDOFF, confirm_result=True)
    async with app.run_test() as pilot:
        await pilot.click("#mode-followup-exec")
        await pilot.pause()
        assert app.events == ["confirm", "apply", "attach"]
        assert app.attached == ["agent"]
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_failed_confirm_keeps_bar_mounted_for_retry() -> None:
    """A refused confirm enqueued nothing — the decision stays owed."""
    app = _AttachBarApp(follow_on=_HANDOFF, confirm_result=False)
    async with app.run_test() as pilot:
        await pilot.click("#mode-followup-plan")
        await pilot.pause()
        assert app.events == ["confirm"]
        assert app.applied == []
        assert app.attached == []
        assert len(app.query(ModeFollowUpBar)) == 1

        # The wire recovers — a retry still applies.
        app._confirm_result = True
        await pilot.click("#mode-followup-plan")
        await pilot.pause()
        assert app.applied == [_PLAN_APPLY]
        assert app.events == ["confirm", "confirm", "apply", "attach"]
        assert app.attached == ["plan"]
        assert len(app.query(ModeFollowUpBar)) == 0


@pytest.mark.asyncio
async def test_confirm_exception_keeps_bar_mounted() -> None:
    """A raising confirm hook is treated as a refused handoff."""
    app = _AttachBarApp(follow_on=_HANDOFF, confirm_raises=True)
    async with app.run_test() as pilot:
        await pilot.click("#mode-followup-exec")
        await pilot.pause()
        assert app.applied == []
        assert app.attached == []
        assert len(app.query(ModeFollowUpBar)) == 1
