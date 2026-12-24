"""UI interaction mixin: status bar, tokens, scroll hydration, spinner, interrupt/quit."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from textual.widget import Widget
    from textual.widgets._scrollbar import ScrollUp

from textual.containers import Container, VerticalScroll
from textual.css.query import NoMatches

from soothe_cli.display.spinner_labels import SPINNER_LABEL_INPUT, mode_aware_spinner_label
from soothe_cli.runtime.state.session_stats import SpinnerStatus
from soothe_cli.runtime.token_events_debug import TokenEventTrace
from soothe_cli.tui.widgets.approval_dock import ApprovalDockBar
from soothe_cli.tui.widgets.loading import LoadingWidget
from soothe_cli.tui.widgets.messages import AssistantMessage, UserMessage
from soothe_cli.tui.widgets.pinned_goal_bar import PinnedGoalBar
from soothe_cli.tui.widgets.queued_goals_bar import QueuedGoalsBar

logger = logging.getLogger(__name__)
_monotonic = time.monotonic

_HYDRATION_CHECK_INTERVAL_SECONDS = 0.08
"""Minimum interval between scroll-triggered hydration checks."""


class _UIMixin:
    """UI interaction: status, tokens, hydration, spinner, quit/interrupt."""

    def _token_event_trace(self) -> TokenEventTrace | None:
        """Return the per-turn token event tracer when the UI adapter is wired."""
        adapter = getattr(self, "_ui_adapter", None)
        if adapter is None:
            return None
        return getattr(adapter, "_token_event_trace", None)

    def on_scroll_up(self, _event: ScrollUp) -> None:
        """Handle scroll up to check if we need to hydrate older messages."""
        self._check_hydration_needed()

    def _update_status(self, message: str) -> None:
        """Update the status bar with a message."""
        if self._status_bar:
            self._status_bar.set_status_message(message)

    def _update_tokens(self, count: int, *, approximate: bool = False) -> None:
        """Update the token count in the status bar.

        Args:
        count: Accumulated loop token usage total.
        approximate: Append "+" to signal a stale/interrupted count.
        """
        if self._status_bar:
            self._status_bar.set_tokens(count, approximate=approximate)

    def _loop_token_total(self) -> int:
        """Return the current cumulative loop usage (display total)."""
        return self._display_token_total()

    def _current_turn_token_total(self) -> int:
        """Best-effort tokens for the in-flight goal (backend vs stream)."""
        goal_total = self._loop_goal_run_tokens
        inflight = getattr(self, "_inflight_turn_stats", None)
        stream_total = inflight.input_tokens + inflight.output_tokens if inflight is not None else 0
        return max(goal_total, stream_total)

    def _display_token_total(self) -> int:
        """Return completed-goal baseline plus the active goal's usage."""
        if self._loop_turn_committed:
            return self._loop_baseline_tokens
        return self._loop_baseline_tokens + self._current_turn_token_total()

    def _refresh_token_displays(self, *, approximate: bool | None = None) -> None:
        """Push token counts to the thinking row and status bar.

        The thinking row shows the **per-goal** token consumption (the active
        goal's usage only), while the status bar always shows the **accumulated
        loop total** (baseline + active goal).
        """
        if approximate is not None:
            self._tokens_approximate = self._tokens_approximate or approximate
        loop_total = self._display_token_total()
        goal_total = self._current_turn_token_total()
        approximate_flag = self._tokens_approximate
        loading_widget = getattr(self, "_loading_widget", None)
        status_bar = getattr(self, "_status_bar", None)
        if loading_widget is not None:
            loading_widget.set_token_usage(goal_total, approximate=approximate_flag)
            target = "thinking_row"
        else:
            target = "status_bar"
        if status_bar:
            self._update_tokens(loop_total, approximate=approximate_flag)
        trace = self._token_event_trace()
        if trace is not None:
            trace.note_display_refresh(display_total=loop_total, target=target)

    def _loop_token_breakdown(self) -> tuple[int, int, int]:
        """Return `(baseline, goal_run, display_total)` for debug tracing."""
        baseline = self._loop_baseline_tokens
        goal_run = self._loop_goal_run_tokens
        return baseline, goal_run, self._display_token_total()

    def _reset_loop_token_usage(
        self,
        loop_id: str | None,
        *,
        baseline: int = 0,
        approximate: bool = False,
    ) -> None:
        """Clear per-loop token counters (loop switch, /clear, or scope change)."""
        self._loop_token_scope_id = str(loop_id or "").strip() or None
        self._loop_baseline_tokens = max(0, baseline)
        self._loop_goal_run_tokens = 0
        self._loop_turn_committed = False
        self._refresh_token_displays(approximate=approximate)

    def _ensure_loop_token_scope(self, loop_id: str | None) -> None:
        """Reset counters when the active loop changes without an explicit reset."""
        lid = str(loop_id or "").strip() or None
        if lid != self._loop_token_scope_id:
            self._reset_loop_token_usage(lid)

    def _begin_loop_turn_tokens(self) -> None:
        """Reset per-goal counters; baseline from prior goals is retained."""
        self._ensure_loop_token_scope(self._lc_loop_id)
        self._loop_goal_run_tokens = 0
        self._loop_turn_committed = False

    def _record_loop_turn_tokens(
        self,
        input_tokens: int,
        output_tokens: int,
        *,
        approximate: bool = False,
    ) -> None:
        """Fold one goal's usage into the loop baseline and refresh the bar."""
        self._ensure_loop_token_scope(self._lc_loop_id)
        stream_total = max(0, input_tokens) + max(0, output_tokens)
        turn_total = max(stream_total, self._loop_goal_run_tokens)
        if turn_total <= 0:
            return
        self._loop_baseline_tokens += turn_total
        self._loop_goal_run_tokens = 0
        self._loop_turn_committed = True
        if approximate:
            self._tokens_approximate = True
        self._refresh_token_displays()

    def _seed_loop_token_from_checkpoint(self, total: int, *, approximate: bool = False) -> None:
        """Seed loop usage from the persisted checkpoint when resuming history."""
        self._reset_loop_token_usage(self._lc_loop_id, baseline=total, approximate=approximate)

    def _apply_authoritative_loop_tokens(
        self,
        goal_run_tokens: int,
        *,
        source: str = "backend",
        token_source: str = "",
    ) -> None:
        """Merge a backend per-goal cumulative total into the live counter.

        ``token_source`` is the provenance the backend attached to the total:
        "estimated" means at least one wave contributed content-based
        estimates, so the display keeps the approximate marker ("N+ tokens").
        Terminal ``completed`` merges are forced (a lower authoritative total
        is a correction, not stale data), while mid-turn merges stay
        monotonic.
        """
        from soothe_cli.runtime.token_usage import coerce_total_tokens_used

        goal_total = coerce_total_tokens_used(goal_run_tokens)
        self._ensure_loop_token_scope(self._lc_loop_id)
        previous_goal = self._loop_goal_run_tokens
        applied = source == "completed" or goal_total > previous_goal
        if applied:
            self._loop_goal_run_tokens = goal_total
        if token_source == "estimated":
            # Sticky: totals mixing estimates with real usage stay approximate.
            self._tokens_approximate = True
        self._refresh_token_displays()
        trace = self._token_event_trace()
        if trace is not None:
            trace.note_authoritative_merge(
                source=source,
                goal_run_total=goal_total,
                previous_goal_run=previous_goal,
                applied=applied,
                display_total=self._display_token_total(),
            )

    def _check_hydration_needed(self) -> None:
        """Check if we need to hydrate messages from the store.

        Called when user scrolls up near the top of visible messages.
        """
        if self._hydrate_in_progress or self._hydrate_scheduled:
            return
        now = _monotonic()
        if (now - self._last_hydration_check_mono) < _HYDRATION_CHECK_INTERVAL_SECONDS:
            return
        self._last_hydration_check_mono = now
        if not self._message_store.has_messages_above:
            return

        try:
            chat = self.query_one("#chat", VerticalScroll)
        except NoMatches:
            logger.debug("Skipping hydration check: #chat container not found")
            return

        scroll_y = chat.scroll_y
        viewport_height = chat.size.height

        if self._message_store.should_hydrate_above(scroll_y, viewport_height):
            self._hydrate_scheduled = True
            self.call_later(self._hydrate_messages_above)

    def _enqueue_hydrated_assistant_render(
        self,
        widget: AssistantMessage,
        content: str,
    ) -> None:
        """Queue hydrated assistant markdown rendering onto a paced drain loop."""
        if not content:
            return
        self._deferred_assistant_renders.append((widget, content))
        if self._assistant_render_drain_scheduled or self._assistant_render_drain_in_progress:
            return
        self._assistant_render_drain_scheduled = True
        self.call_later(lambda: asyncio.create_task(self._drain_hydrated_assistant_renders()))

    async def _drain_hydrated_assistant_renders(self) -> None:
        """Render hydrated assistant markdown in small batches to keep scroll responsive."""
        if self._assistant_render_drain_in_progress:
            self._assistant_render_drain_scheduled = True
            return
        self._assistant_render_drain_scheduled = False
        self._assistant_render_drain_in_progress = True
        try:
            batch_start = _monotonic()
            batch_count = 0
            # Keep each drain short; schedule follow-up work for remaining cards.
            while self._deferred_assistant_renders and batch_count < 2:
                if (_monotonic() - batch_start) > 0.03:
                    break
                widget, content = self._deferred_assistant_renders.popleft()
                if not widget.is_attached:
                    continue
                await widget.set_content(content)
                batch_count += 1
                await asyncio.sleep(0)
        finally:
            self._assistant_render_drain_in_progress = False
            if self._deferred_assistant_renders:
                self._assistant_render_drain_scheduled = True
                self.call_later(
                    lambda: asyncio.create_task(self._drain_hydrated_assistant_renders())
                )

    async def _hydrate_messages_above(self) -> None:
        """Hydrate older messages when user scrolls near the top.

        This recreates widgets for archived messages and inserts them
        at the top of the messages container.
        """
        self._hydrate_scheduled = False
        if self._hydrate_in_progress:
            return
        self._hydrate_in_progress = True
        try:
            if not self._message_store.has_messages_above:
                return

            try:
                chat = self.query_one("#chat", VerticalScroll)
            except NoMatches:
                logger.debug("Skipping hydration: #chat not found")
                return

            try:
                messages_container = self.query_one("#messages", Container)
            except NoMatches:
                logger.debug("Skipping hydration: #messages not found")
                return

            to_hydrate = self._message_store.get_messages_to_hydrate()
            if not to_hydrate:
                return

            old_scroll_y = chat.scroll_y
            first_child = messages_container.children[0] if messages_container.children else None

            # Build widgets in chronological order, then mount in reverse so
            # each is inserted before the previous first_child, resulting in
            # correct chronological order in the DOM.
            hydrated_count = 0
            hydrated_widgets: list[tuple[Widget, Any]] = []  # (widget, msg_data)
            for msg_data in to_hydrate:
                try:
                    from soothe_cli.commands.binding import (
                        is_restorable_message_data,
                        message_to_widget,
                    )

                    if not is_restorable_message_data(msg_data):
                        continue
                    widget = message_to_widget(msg_data)
                    hydrated_widgets.append((widget, msg_data))
                except Exception:
                    logger.warning(
                        "Failed to create widget for message %s",
                        msg_data.id,
                        exc_info=True,
                    )

            mounted_messages: list[Any] = []
            for widget, msg_data in reversed(hydrated_widgets):
                try:
                    if first_child:
                        await messages_container.mount(widget, before=first_child)
                    else:
                        await messages_container.mount(widget)
                    first_child = widget
                    hydrated_count += 1
                    mounted_messages.append(msg_data)
                    # Queue markdown rendering so hydration mounts stay responsive.
                    if isinstance(widget, AssistantMessage) and msg_data.content:
                        self._enqueue_hydrated_assistant_render(widget, msg_data.content)
                except Exception:
                    logger.warning(
                        "Failed to mount hydrated widget %s",
                        widget.id,
                        exc_info=True,
                    )

            # Only update store for the number we actually mounted
            if hydrated_count > 0:
                self._message_store.mark_hydrated(hydrated_count)

            # Adjust scroll position to maintain the user's view.
            # Prefer cached measured heights (captured when pruning), and
            # fall back to a conservative estimate when unavailable.
            estimated_height_per_message = 5  # terminal rows, fallback estimate
            added_height = sum(
                int(msg_data.height_hint or estimated_height_per_message)
                for msg_data in mounted_messages
            )
            chat.scroll_y = old_scroll_y + added_height

            # If the user is still near the top and we still have history above,
            # schedule one more hydration pass (debounced by flags).
            if self._message_store.should_hydrate_above(chat.scroll_y, chat.size.height):
                self._hydrate_scheduled = True
                self.call_later(self._hydrate_messages_above)
        finally:
            self._hydrate_in_progress = False

    async def _set_spinner(
        self,
        status: SpinnerStatus,
        *,
        show_interrupt_hint: bool = False,
        hint_extra: str | None = None,
        turn_start_mono: float | None = None,
        reset_turn_start_only: bool = False,
    ) -> None:
        """Show, update, or hide the loading spinner.

        Args:
        status: The spinner status to display, or `None` to hide.
        show_interrupt_hint: When `True`, append an esc-to-interrupt hint on the row.
        hint_extra: Optional hint segment before elapsed time (e.g. `attempt 2/3`).
        turn_start_mono: Optional monotonic anchor for elapsed time on the thinking row.
        reset_turn_start_only: When `True`, only re-anchor elapsed time without changing
        the visible status or hiding the row.
        """
        if reset_turn_start_only:
            if turn_start_mono is not None and self._loading_widget is not None:
                self._loading_widget.reset_turn_start_mono(turn_start_mono)
            return

        # Mode-aware phase labels: on plan/ask turns execution-flavored words
        # become "Planning/Researching (read-only)" so a read-only turn never
        # looks like a mutating agent turn. The adapter's interaction_mode is
        # set per turn before the first spinner update.
        adapter = getattr(self, "_ui_adapter", None)
        if adapter is not None:
            status = mode_aware_spinner_label(status, getattr(adapter, "interaction_mode", None))

        if status is None:
            # Hide — park the slime duet asleep on the tip row where it stopped.
            slime_state = None
            if self._loading_widget:
                slime_state = self._loading_widget.dormant_duet_state()
                await self._loading_widget.remove()
                self._loading_widget = None
            self._connect_spinner_start_mono = None
            if self._tip_row is not None:
                self._tip_row.display_sleeping_duet(slime_state)
            self._show_tip_row()
            return

        self._hide_tip_row()
        thinking_status = self.query_one("#thinking-status", Container)

        connect_start_mono: float | None = None
        if not self._agent_running:
            if self._connect_spinner_start_mono is None:
                self._connect_spinner_start_mono = _monotonic()
            connect_start_mono = self._connect_spinner_start_mono

        if self._loading_widget is None:
            # Create new
            if turn_start_mono is not None:
                turn_mono = turn_start_mono
            elif self._agent_running:
                turn_mono = self._inflight_turn_start
            else:
                turn_mono = connect_start_mono
            self._loading_widget = LoadingWidget(
                status,
                turn_start_mono=turn_mono,
                show_interrupt_hint=show_interrupt_hint,
                hint_extra=hint_extra,
                on_tick=self._refresh_token_displays,
                # Wake the slime up where it dozed off (if it was sleeping).
                slime_state=(
                    self._tip_row.take_slime_state() if self._tip_row is not None else None
                ),
                # Only goal turns animate the duet; the daemon-connect wait
                # (no goal submitted yet) shows a bare spinner row. The CLI
                # sprite knob suppresses the duet for both.
                animate_slime=self._agent_running and self._show_sprite,
            )
            await thinking_status.mount(self._loading_widget)
        else:
            if turn_start_mono is not None:
                self._loading_widget.reset_turn_start_mono(turn_start_mono)
            elif self._agent_running:
                self._loading_widget.set_turn_start_mono(self._inflight_turn_start)
            elif connect_start_mono is not None:
                self._loading_widget.set_turn_start_mono(connect_start_mono)
            if self._loading_widget.parent is not thinking_status:
                if self._loading_widget.is_attached:
                    await self._loading_widget.remove()
                await thinking_status.mount(self._loading_widget)
            # Update existing (also clears a clarification pause)
            self._loading_widget.activate_status(
                status,
                show_interrupt_hint=show_interrupt_hint,
                hint_extra=hint_extra,
            )
            # Keep the duet gate in sync (a goal turn may reuse a widget
            # created while idle, e.g. the daemon-connect wait).
            self._loading_widget.set_animate_slime(self._agent_running and self._show_sprite)
            self._loading_widget._on_tick = self._refresh_token_displays
        self._refresh_token_displays()
        # NOTE: Don't call anchor() here - it would re-anchor and drag user back
        # to bottom if they've scrolled away during streaming

    async def _pause_spinner(self, status: str = SPINNER_LABEL_INPUT) -> None:
        """Pause the thinking-row spinner while blocked on user input."""
        if self._loading_widget is None:
            await self._set_spinner(status)
        if self._loading_widget is not None:
            self._loading_widget.pause(status)

    async def _resume_spinner(self) -> None:
        """Resume the thinking-row spinner after a clarification pause."""
        if self._loading_widget is not None:
            self._loading_widget.resume()

    def _show_tip_row(self) -> None:
        """Show the rotating tip in the thinking row when the loop is idle."""
        if self._tip_row is not None:
            self._tip_row.display = True

    def _hide_tip_row(self) -> None:
        """Hide the tip row so the thinking spinner gets the full row."""
        if self._tip_row is not None:
            self._tip_row.display = False

    def action_toggle_plan_quick_view(self) -> None:
        """Expand or collapse the in-flow plan panel above the thinking row."""
        if self.screen.is_modal:
            return
        overlay = self._get_plan_quick_view_overlay()
        if overlay is None:
            return
        overlay.toggle()

    def action_toggle_pinned_goal(self) -> None:
        """Force-hide or re-enable the pinned goal bar (Ctrl+g).

        When force-hidden, scroll-driven visibility is suppressed until
        toggled back.
        """
        if self.screen.is_modal:
            return
        try:
            bar = self.query_one("#pinned-goal", PinnedGoalBar)
        except NoMatches:
            return
        if bar.toggle_user_override():
            return  # bar is now force-hidden
        # Re-enabled: evaluate visibility and content from the current
        # scroll position.
        self._sync_pinned_goal_visibility()

    def action_focus_queued_goals(self) -> None:
        """Focus the queued goals bar (Ctrl+q).

        When the bar has queued goals, moves keyboard focus to it so the
        user can navigate with arrow keys, edit with Enter, or cancel
        with Esc. When the queue is empty, this is a no-op.
        """
        if self.screen.is_modal:
            return
        try:
            bar = self.query_one("#queued-goals", QueuedGoalsBar)
        except NoMatches:
            return
        if not bar.has_goals:
            return
        bar.activate()

    def action_focus_approvals(self) -> None:
        """Focus the pending approval card in the dock (Ctrl+r).

        Mirrors ``action_focus_queued_goals``: jumps keyboard focus to the
        interactive head card so the user can answer with ↑/↓/Enter without
        the dock ever having stolen focus. No-op when the dock is empty or a
        modal is open. The user's explicit move cancels any pending automatic
        focus request first so it cannot yank focus back afterwards.
        """
        if self.screen.is_modal:
            return
        try:
            dock = self.query_one("#approval-dock", ApprovalDockBar)
        except NoMatches:
            return
        head = dock.head_widget
        if head is None:
            return
        coordinator = getattr(self, "_focus_coordinator", None)
        if coordinator is not None:
            coordinator.cancel_pending(reason="user requested approval focus")
        with suppress(Exception):
            head.focus(scroll_visible=False)

    def _on_chat_scroll_y_changed(self, _old: float, _new: float) -> None:
        """React to chat scroll position changes to show/hide the pinned bar.

        The bar appears when the user scrolls away from the bottom, showing
        the goal belonging to the content currently on screen — not
        necessarily the absolute latest goal in the conversation. When
        scrolled back to the bottom, the bar hides.
        """
        if self._pinned_goal_check_scheduled:
            return
        self._pinned_goal_check_scheduled = True
        self.call_later(self._sync_pinned_goal_visibility)

    def _sync_pinned_goal_visibility(self) -> None:
        """Evaluate scroll position and update the pinned goal bar.

        Deferred from `_on_chat_scroll_y_changed` so that widget regions
        are up to date after the scroll-layout pass.
        """
        self._pinned_goal_check_scheduled = False
        try:
            chat = self.query_one("#chat", VerticalScroll)
            bar = self.query_one("#pinned-goal", PinnedGoalBar)
        except NoMatches:
            return

        if chat.is_vertical_scroll_end:
            # At the bottom — latest message is visible in the chat flow.
            bar.set_visible(False)
            return

        # Find the most recent UserMessage at or above the viewport bottom.
        content = self._find_visible_user_goal(chat)
        if content is not None:
            bar.set_message(content)
            bar.set_visible(True)
        else:
            bar.set_visible(False)

    def _find_visible_user_goal(self, chat: VerticalScroll) -> str | None:
        """Find the most recent UserMessage at or above the viewport bottom.

        This identifies the goal that triggered the content the user is
        currently looking at, rather than the absolute latest goal in the
        conversation.

        Args:
        chat: The chat VerticalScroll widget.

        Returns:
        The content of the most recent in-view UserMessage, or `None`.
        """
        try:
            messages = self.query_one("#messages", Container)
        except NoMatches:
            return None

        chat_bottom = chat.region.y + chat.region.height
        latest_content: str | None = None

        for widget in messages.children:
            if not isinstance(widget, UserMessage):
                continue
            # Skip widgets that haven't been laid out yet (zero-size region).
            if widget.region.height == 0:
                continue
            # A widget at or above the viewport bottom is either visible
            # in the viewport or has been scrolled past. Either way, it's
            # the goal that "owns" the content currently on screen.
            if widget.region.y <= chat_bottom:
                latest_content = widget._content

        return latest_content

    def _update_pinned_goal(self, text: str) -> None:
        """Store the latest user message as fallback content on the bar.

        When the user scrolls up, `_sync_pinned_goal_visibility` overrides
        this with the goal belonging to the content currently on screen.
        This fallback is used when no UserMessage widget is in the DOM
        (e.g., all pruned during aggressive scroll).

        Args:
        text: The user message content to pin at the top.
        """
        try:
            bar = self.query_one("#pinned-goal", PinnedGoalBar)
        except NoMatches:
            return
        bar.set_message(text)
