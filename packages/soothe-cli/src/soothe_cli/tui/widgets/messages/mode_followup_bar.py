"""Keyboard-selectable follow-on options mounted at turn terminal.

The bar is the client face of a parked user-confirmed handoff: the operator
confirms the continuation ("Execute in agent mode" sends `loop_follow_on`
with `as_mode="agent"`, "Draft a plan" with `as_mode="plan"`; the daemon owns
the enqueue) or dismisses it. Row order follows the producing goal's mode —
agent-origin defaults to agent execution, ask-origin to the plan-first
ladder — so Enter never flips a normal agent session into plan mode.

The bar never self-focuses on mount; the mounting surface calls
`claim_keyboard_focus()`, which takes the docked-head-card authority through
the focus coordinator so teardown refocus cannot steal the keyboard while a
decision is owed. The bar removes itself after a confirmed decision; a confirm
the daemon did not accept keeps the bar mounted so the operator can retry.
"""

from __future__ import annotations

import logging
from contextlib import suppress
from typing import Any

from textual import on
from textual.binding import Binding
from textual.containers import Vertical
from textual.content import Content
from textual.events import Click
from textual.widgets import Static

from soothe_cli.display import theme
from soothe_cli.display.card import _assemble_card_header
from soothe_cli.tui.focus import FocusPriority
from soothe_cli.tui.widgets.clipboard import screen_has_text_selection

logger = logging.getLogger(__name__)

_PLAN_ROW_ID = "mode-followup-plan"
_EXEC_ROW_ID = "mode-followup-exec"

# (row id, composer mode, label, description) — order is the keyboard order.
_OPTIONS: tuple[tuple[str, str, str, str], ...] = (
    (
        _PLAN_ROW_ID,
        "plan",
        "Draft a plan",
        "Continue as a Plan-mode goal — the plan review approve then executes.",
    ),
    (
        _EXEC_ROW_ID,
        "auto",
        "Execute in agent mode",
        "Confirm the handoff — the implementation runs now with full tools.",
    ),
)

# Display order (positions into `_OPTIONS`) by the producing goal's mode:
# agent-origin defaults to agent execution (Enter must not flip a normal
# agent session into plan mode); ask-origin keeps the plan-first ladder;
# legacy parks without `origin_mode` render in today's order.
_PLAN_FIRST_ROWS: tuple[int, ...] = (0, 1)
_EXEC_FIRST_ROWS: tuple[int, ...] = (1, 0)

_NOTIFY_BY_MODE: dict[str, str] = {
    "plan": "Handoff confirmed — drafting a plan for review.",
    "auto": "Handoff confirmed — executing in agent mode.",
}


class ModeFollowUpBar(Vertical):
    """Keyboard-selectable follow-on handoff confirmations."""

    can_focus = True

    # Transient transcript card: removed on decision, never persisted to the store.
    transient_card = True

    BINDINGS = [
        Binding("up", "prev_option", "Prev option", show=False),
        Binding("down", "next_option", "Next option", show=False),
        Binding("enter", "apply_highlighted", "Apply", show=False),
        Binding("1", "pick(0)", "Draft a plan", show=False),
        Binding("2", "pick(1)", "Execute in agent mode", show=False),
        Binding("escape", "dismiss", "Dismiss", show=False),
    ]

    DEFAULT_CSS = """
    ModeFollowUpBar {
        height: auto;
        padding: 0 1;
        margin: 0 0 1 0;
        background: transparent;
    }

    ModeFollowUpBar .mfb-separator {
        height: 1;
        color: $text-muted 30%;
        padding: 0;
        margin: 0;
    }

    ModeFollowUpBar .mfb-title {
        height: auto;
        color: $warning;
        text-style: bold;
        padding: 0;
        margin: 0;
    }

    ModeFollowUpBar .mfb-option {
        height: auto;
        width: 1fr;
        padding: 0;
        margin: 0;
        color: $text;
    }

    ModeFollowUpBar .mfb-option.is-highlighted {
        color: $text;
        text-style: bold;
    }

    ModeFollowUpBar .mfb-option-desc {
        height: auto;
        width: 1fr;
        padding: 0;
        margin: 0;
        color: $text-muted;
    }

    ModeFollowUpBar .mfb-hint {
        height: 1;
        padding: 0;
        margin: 0;
        color: $text-muted;
    }
    """

    def __init__(self, *, follow_on: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._follow_on = dict(follow_on) if isinstance(follow_on, dict) else {}
        # Seed the row order (and thus the Enter default) from the producing
        # goal's mode. A handoff that already carries an approved plan artifact
        # must default to execution — re-planning an approved plan only loops
        # the session back into another plan review.
        origin_mode = str(self._follow_on.get("origin_mode") or "").strip()
        has_approved_plan = bool(str(self._follow_on.get("plan_path") or "").strip())
        if origin_mode == "agent" or has_approved_plan:
            self._rows = _EXEC_FIRST_ROWS
        else:
            self._rows = _PLAN_FIRST_ROWS
        self._highlighted = 0
        self._applied = False

    # ── Keyboard focus (mount-site driven) ──────────────────────────

    def claim_keyboard_focus(self) -> None:
        """Claim keyboard focus for the bar via the app's focus coordinator.

        Called by the mounting surface, never from `on_mount`: the operator
        owes a decision, so the bar takes the docked-head-card authority —
        a protected region plus a converging focus request — and weaker
        automatic refocus cannot steal the keyboard until the bar is
        answered. Harnesses without a coordinator fall back to a plain
        focus.
        """
        coordinator = getattr(self.app, "_focus_coordinator", None)
        if coordinator is None:
            with suppress(Exception):
                self.focus(scroll_visible=False)
            return
        coordinator.claim_region(self, FocusPriority.APPROVAL_HEAD, reason="follow-up bar")
        coordinator.request_focus(self, FocusPriority.APPROVAL_HEAD, reason="follow-up bar")

    # ── Compose ──────────────────────────────────────────────────────

    def _title_content(self) -> Content:
        """Card header — same assembly as the plan-review card."""
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001
            colors = theme.DARK_COLORS
        return _assemble_card_header(self, "Next step", status="pending", accent=colors.warning)

    def compose(self) -> Any:
        yield Static("─" * 60, classes="mfb-separator", markup=False)
        yield Static(self._title_content(), classes="mfb-title", markup=False)
        for pos, opt_index in enumerate(self._rows):
            row_id, _mode, _label, desc = _OPTIONS[opt_index]
            yield Static(
                self._option_text(pos),
                id=row_id,
                classes="mfb-option" + (" is-highlighted" if pos == self._highlighted else ""),
                markup=False,
            )
            yield Static(
                f"     {desc}",
                classes="mfb-option-desc",
                markup=False,
            )
        yield Static(
            "  ↑/↓ choose · Enter apply · Esc dismiss",
            classes="mfb-hint",
            markup=False,
        )
        yield Static("─" * 60, classes="mfb-separator", markup=False)

    def _option_text(self, pos: int) -> str:
        """Row text with the ``❯`` marker on the highlighted option."""
        label = _OPTIONS[self._rows[pos]][2]
        marker = "❯ " if pos == self._highlighted else "  "
        return f"  {marker}{pos + 1}. {label}"

    # ── Highlight updates ────────────────────────────────────────────

    def _refresh_highlight(self) -> None:
        """Re-render the option rows and toggle the highlight class."""
        for pos, opt_index in enumerate(self._rows):
            row_id = _OPTIONS[opt_index][0]
            try:
                row = self.query_one(f"#{row_id}", Static)
            except Exception:  # noqa: BLE001
                continue
            row.update(self._option_text(pos))
            if pos == self._highlighted:
                row.add_class("is-highlighted")
            else:
                row.remove_class("is-highlighted")

    # ── Keybinding actions ─────────────────────────────────────────

    def action_prev_option(self) -> None:
        self._highlighted = (self._highlighted - 1) % len(self._rows)
        self._refresh_highlight()

    def action_next_option(self) -> None:
        self._highlighted = (self._highlighted + 1) % len(self._rows)
        self._refresh_highlight()

    async def action_apply_highlighted(self) -> None:
        await self._apply(self._highlighted)

    async def action_pick(self, index: int) -> None:
        await self._apply(index)

    async def action_dismiss(self) -> None:
        """Dismiss the bar and the parked handoff; refocus the chat input."""
        if self._applied:
            return
        self._applied = True
        app = self.app
        dismiss = getattr(app, "dismiss_pending_follow_on", None)
        if callable(dismiss):
            try:
                await dismiss(self._follow_on)
            except Exception:  # noqa: BLE001 — resilient adapter error handling
                logger.debug("Failed to dismiss pending follow-on", exc_info=True)
        # Remove (releasing the focus claim) before refocusing: an active
        # APPROVAL_HEAD claim would drop the weaker chat-input request.
        await self._remove_self()
        focus = getattr(app, "focus_primary_input", None)
        if callable(focus):
            focus()

    # ── Click handling ───────────────────────────────────────────────

    @on(Click)
    async def _on_click(self, event: Click) -> None:
        """Apply a clicked option; a click elsewhere starts keyboard mode."""
        if screen_has_text_selection(self.screen):
            return
        event.stop()
        target_id = str(getattr(event.widget, "id", "") or "")
        for pos, opt_index in enumerate(self._rows):
            if target_id == _OPTIONS[opt_index][0]:
                await self._apply(pos)
                return
        # Click outside the option rows — focus the card so ↑/↓/Enter work
        # (same focus-on-click contract as the plan-review card).
        self.focus(scroll_visible=False)

    # ── Apply ────────────────────────────────────────────────────────

    async def _apply(self, pos: int) -> None:
        """Apply the option at display position *pos* and remove the bar."""
        if self._applied:
            return
        self._applied = True
        row_id, mode, _label, _desc = _OPTIONS[self._rows[pos]]
        message = _NOTIFY_BY_MODE.get(mode, "")
        await self._apply_mode(mode, message)

    async def _apply_mode(self, mode: str, message: str) -> None:
        """Confirm the handoff (as_mode per the option), align badge, remove.

        The daemon owns the follow-on enqueue (same contract as plan-review
        approve), including the continuation turn's interaction mode. The
        composer therefore always returns to agent mode after a decision: a
        one-off "Draft a plan" choice must not stick the session into plan
        mode, which would silently turn every later typed prompt into another
        plan-mode goal. After a successful confirm the app attaches its reader
        to the daemon-owned continuation turn; a failed confirm keeps the bar
        mounted so the operator can retry or dismiss.
        """
        app = self.app
        as_mode = "plan" if mode == "plan" else "agent"
        confirm = getattr(app, "confirm_pending_follow_on", None)
        if callable(confirm):
            try:
                confirmed = await confirm(self._follow_on, as_mode=as_mode)
            except Exception:  # noqa: BLE001 — resilient adapter error handling
                logger.debug("Failed to confirm pending follow-on", exc_info=True)
                confirmed = False
            if confirmed is False:
                # Nothing was enqueued — keep the decision surface mounted.
                self._applied = False
                return
        apply = getattr(app, "apply_composer_mode", None)
        if callable(apply):
            apply("auto", notify_message=message)
        # Remove (releasing the focus claim) before refocusing: an active
        # APPROVAL_HEAD claim would drop the weaker chat-input request.
        await self._remove_self()
        attach = getattr(app, "attach_confirmed_follow_on_turn", None)
        if callable(attach):
            try:
                await attach(as_mode=as_mode)
            except Exception:  # noqa: BLE001 — resilient adapter error handling
                logger.debug("Failed to attach to confirmed follow-on turn", exc_info=True)
        focus = getattr(app, "focus_primary_input", None)
        if callable(focus):
            focus()

    async def _remove_self(self) -> None:
        coordinator = getattr(self.app, "_focus_coordinator", None)
        if coordinator is not None:
            coordinator.release_region(self)
        try:
            await self.remove()
        except Exception:  # noqa: BLE001 — removal races are benign
            logger.debug("ModeFollowUpBar already removed", exc_info=True)


__all__ = ["ModeFollowUpBar"]
