"""Docked approval bar — pinned multi-approval UI.

Hosts pending clarification/approval cards at the bottom of the message area,
directly above the queued-goals bar. Unlike the transcript, the dock is never
flushed by new messages; on a decision the submitted card relocates into the
transcript as the record.

Ordering is head-first: only the head card is interactive; queued cards render
as one-line waiting rows until the resume turn for the previous answer
completes (`promote_next`). This matches the relay inbox's FIFO answer pairing
without any wire changes.
"""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from textual import events
from textual.containers import Vertical
from textual.widgets import Static

from soothe_cli.tui.focus import FocusCoordinator, FocusPriority
from soothe_cli.tui.hitl_vocabulary import (
    ORIGIN_PLAN_MODE_REVIEW,
    ORIGIN_TOOL_APPROVAL,
)

__all__ = ["ApprovalDockBar"]

_STATIC_MAX_ROWS = 56
"""Absolute dock cap; mirrors the `max-height` in ApprovalDockBar.DEFAULT_CSS."""

_DEFAULT_CHROME_RESERVE_ROWS = 10
"""Reserve used when sibling chrome heights are not yet measurable."""


class _WaitingRow(Static):
    """One-line placeholder for a queued (non-head) approval card."""

    DEFAULT_CSS = """
    _WaitingRow {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    """


def _card_label(widget: Any) -> str:
    """Short label for a waiting row (tool name for approvals, else question)."""
    origin = str(getattr(widget, "_origin_node", "") or "")
    questions = list(getattr(widget, "_questions", []) or [])
    if not questions:
        return "approval"
    q0 = questions[0]
    header = q0.get("header", "") if isinstance(q0, dict) else str(q0)
    if origin == ORIGIN_TOOL_APPROVAL:
        from soothe_cli.tui.widgets.messages.structured_ask_user import (
            tool_label_from_header,
        )

        return tool_label_from_header(header)
    question = q0.get("question", "") if isinstance(q0, dict) else str(q0)
    question = question.strip() or header.strip() or "approval"
    return question if len(question) <= 60 else question[:57] + "…"


class ApprovalDockBar(Vertical):
    """Pinned approval dock: head card + queued waiting rows.

    Hidden while empty. Cards are `StructuredAskUserWidget` instances created
    by `_mount_manual_clarification_input`; the dock owns their DOM placement
    but not their lifecycle decisions (submit/abandon bubble to the app).
    """

    DEFAULT_CSS = """
    ApprovalDockBar {
        height: auto;
        /* Absolute row cap — vh/% units do not resolve while the auto-height
        parent (#bottom-app-container) measures its children, so a vh cap
        inflates the docked container by the card's unclamped height and
        pushes the chat input off the screen bottom. Static cap leaves room
        for a plan-review head card (40-row body preview + card chrome);
        _clamp_to_viewport shrinks it on small terminals. */
        max-height: 56;
        overflow-y: auto;
        scrollbar-visibility: visible;
        scrollbar-size-vertical: 1;
        display: none;
        border-top: solid $border-blurred;
        background: $surface;
    }
    ApprovalDockBar #approval-dock-header {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    """

    def __init__(self, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(**kwargs)
        self._cards: list[Any] = []
        """Pending cards in arrival order (head first)."""
        self._rows: dict[int, _WaitingRow] = {}
        """Waiting row per queued (non-head) card, keyed by id(card)."""
        self._last_cap: int | None = None
        """Last applied viewport cap; None until the first clamp."""
        self._clamp_scheduled = False
        """True while a post-refresh clamp pass is already queued."""

    # ── State ────────────────────────────────────────────────────────

    def compose(self):  # noqa: ANN201
        """Header row; cards and waiting rows mount after it."""
        yield Static("", id="approval-dock-header")

    @property
    def pending_count(self) -> int:
        """Number of pending approval cards (head + waiting)."""
        return len(self._cards)

    @property
    def has_pending(self) -> bool:
        """True while at least one approval awaits a decision."""
        return bool(self._cards)

    @property
    def head_widget(self) -> Any | None:
        """The interactive head card, or None when the dock is empty."""
        return self._cards[0] if self._cards else None

    # ── Mutations ────────────────────────────────────────────────────

    async def push_card(self, widget: Any) -> bool:
        """Add a pending card. First card becomes the interactive head.

        Returns:
            False when the card is already docked (duplicate push); True otherwise.
        """
        if any(card is widget for card in self._cards):
            return False
        self._cards.append(widget)
        if len(self._cards) == 1:
            await self.mount(widget)
        else:
            row = _WaitingRow(
                f"· {_card_label(widget)} — waiting (answer #1 first)",
                classes="approval-dock-waiting",
            )
            self._rows[id(widget)] = row
            await self.mount(row)
        self._sync()
        self._autofocus_head()
        return True

    async def pop_card(self, widget: Any) -> bool:
        """Remove a card (or its waiting row).

        Promotion belongs to the turn lifecycle: the next card becomes
        answerable when the resume turn ends, or immediately after an
        abandoned card (no turn is sent).

        Returns:
        True when the card was docked and has been removed.
        """
        for i, card in enumerate(self._cards):
            if card is widget:
                # Release the popped card's protected-region claim *before*
                # removing it: _release_claims() only walks the remaining
                # _cards, and the card is re-mounted into the transcript (so
                # the coordinator's unmounted-claim pruning never fires). A
                # stale APPROVAL_HEAD claim would permanently block the
                # weaker CHAT_INPUT refocus after every answer.
                coordinator = self._coordinator()
                if coordinator is not None:
                    coordinator.release_region(card)
                del self._cards[i]
                self._release_claims()
                row = self._rows.pop(id(widget), None)
                if row is not None:
                    await row.remove()
                elif card.is_mounted:
                    await card.remove()
                self._sync()
                return True
        return False

    async def promote_next(self) -> bool:
        """Promote the first waiting card to interactive head (if any).

        Called at turn end so the next queued approval only becomes
        answerable once the previous answer's resume turn has completed.
        """
        if not self._cards or self._cards[0].is_mounted:
            return False
        head = self._cards[0]
        row = self._rows.pop(id(head), None)
        if row is not None:
            await row.remove()
        # Insert directly after the header so the interactive card renders
        # above the remaining waiting rows regardless of mount order.
        with suppress(Exception):
            header = self.query_one("#approval-dock-header")
            await self.mount(head, after=header)
            self._sync()
            self._autofocus_head()
            return True
        await self.mount(head)
        self._sync()
        self._autofocus_head()
        return True

    def clear_pending(self) -> None:
        """Remove all cards and waiting rows (/clear, loop switch).

        Sync entry point (called from `clear_live_session_ui`); the DOM
        removal is scheduled on the app's message loop.
        """
        self._release_claims()
        self._cards.clear()
        self._rows.clear()
        with suppress(Exception):
            self.call_next(self._clear_dom)

    async def _clear_dom(self) -> None:
        """Remove docked cards/rows from the DOM (async tail of clear)."""
        with suppress(Exception):
            for child in list(self.children):
                if child.id != "approval-dock-header":
                    await child.remove()
        self._sync()

    # ── Internals ────────────────────────────────────────────────────

    def on_resize(self, event: events.Resize) -> None:
        """Keep the dock within the viewport whenever its size is recomputed."""
        self._clamp_to_viewport()

    def reclamp_to_viewport(self) -> None:
        """Recompute the cap after a sibling chrome widget changes height."""
        self._clamp_to_viewport()

    def _clamp_to_viewport(self) -> None:
        """Cap the dock so the dock plus the bottom chrome fit the screen.

        CSS-only caps cannot express "dock + input + status bar ≤ screen":
        vh/% units do not resolve while the auto-height docked container
        measures its children (they inflate the container by the card's
        unclamped height, pushing the chat input off the screen bottom), and
        absolute caps clip on small terminals. The cap is therefore computed
        from the live screen height minus the heights of the sibling chrome
        rows that share ``#bottom-app-container`` with the dock.

        A single post-refresh pass runs because sibling heights may be
        stale during the first layout pass. ``_clamp_scheduled`` keeps at
        most one such pass queued, so a burst of resize events (window drag)
        cannot pile up redundant layout callbacks. Converges: the style is
        only written when the cap actually changes, so after layout settles
        no further pass is scheduled — at most one extra pass per cap change.
        """
        try:
            screen_h = self.screen.size.height
            reserve = 1  # #bottom-app-container's bottom margin
            parent = self.parent
            if parent is not None:
                for sibling in parent.children:
                    if sibling is self:
                        continue
                    reserve += sibling.size.height or 1
            else:
                reserve += _DEFAULT_CHROME_RESERVE_ROWS
        except Exception:  # noqa: BLE001
            return
        # Never raise the cap above the space the bottom chrome leaves: on a
        # short terminal with the plan panel expanded the dock must shrink
        # (it scrolls) instead of pushing the chat input off the screen. The
        # static cap stays authoritative on tall terminals — the clamp only
        # shrinks, it never widens the dock.
        cap = min(_STATIC_MAX_ROWS, max(1, screen_h - reserve))
        if self._last_cap != cap:
            self._last_cap = cap
            self.styles.max_height = cap
            # Sibling heights may have been stale during the first layout
            # pass; recompute once layout settles. Coalesce concurrent
            # triggers into a single queued pass via _clamp_scheduled.
            if not self._clamp_scheduled:
                self._clamp_scheduled = True
                try:
                    self.call_after_refresh(self._clamp_after_refresh)
                except Exception:  # noqa: BLE001
                    self._clamp_scheduled = False

    def _clamp_after_refresh(self) -> None:
        """Run the deferred clamp pass and clear the scheduling guard."""
        self._clamp_scheduled = False
        self._clamp_to_viewport()

    def _autofocus_head(self) -> None:
        """Focus the head card whenever it becomes interactive.

        Every docked card is an operator decision point, so the head card
        takes focus the moment it lands (and again on promote), regardless
        of origin (plan review / ask_user / tool approval) or composer mode.
        The request is arbitrated by the app's focus coordinator:
        convergence retries cover the mount/layout window, and the head
        card is claimed as a protected region so weaker automatic requests
        (turn teardown chat-input refocus) cannot steal focus back until
        the card is answered. Clicking the chat input or Tab
        moves focus back — user moves always win.
        """
        if not self._cards:
            return
        head = self._cards[0]
        if bool(getattr(head, "_submitted", False)):
            return
        coordinator = self._coordinator()
        if coordinator is None:
            with suppress(Exception):
                head.focus(scroll_visible=False)
            return
        coordinator.claim_region(head, FocusPriority.APPROVAL_HEAD, reason="docked head card")
        coordinator.request_focus(head, FocusPriority.APPROVAL_HEAD, reason="docked head card")

    def _coordinator(self) -> FocusCoordinator | None:
        """The app's focus coordinator, or None in harnesses without one."""
        return getattr(self.app, "_focus_coordinator", None)

    def _release_claims(self) -> None:
        """Release every protected-region claim this dock holds."""
        coordinator = self._coordinator()
        if coordinator is None:
            return
        for card in self._cards:
            coordinator.release_region(card)

    def _sync(self) -> None:
        """Refresh the header label and empty-state visibility."""
        self._clamp_to_viewport()
        with suppress(Exception):
            if not self._cards:
                self.display = False
                return
            self.display = True
            header = self.query_one("#approval-dock-header", Static)
            n = len(self._cards)
            origin = str(getattr(self._cards[0], "_origin_node", "") or "")
            if origin == ORIGIN_PLAN_MODE_REVIEW:
                label = "Plan review"
            elif origin == ORIGIN_TOOL_APPROVAL:
                label = "Tool approval" if n == 1 else "Tool approvals"
            else:
                label = "Clarification" if n == 1 else "Clarifications"
            header.update(f"⏸ {label} ({n} pending)")
