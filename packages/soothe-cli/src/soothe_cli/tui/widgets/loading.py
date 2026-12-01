"""Loading widget with animated spinner for agent activity."""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING, Any

from textual.content import Content
from textual.widgets import Static

from soothe_cli.display import theme
from soothe_cli.runtime.presentation.duration_format import format_running_elapsed
from soothe_cli.runtime.state.session_stats import format_token_count
from soothe_cli.settings import get_glyphs
from soothe_cli.tui.anim_clock import AnimationClock, get_anim_clock
from soothe_cli.tui.widgets.slime import (
    GIRL_SLEEP_SPRITE,
    SLEEP_SPRITE,
    SlimeDuet,
    SlimeState,
    run_duet_segment,
    sleeping_duet_segment,
)

if TYPE_CHECKING:
    from textual import events
    from textual.await_remove import AwaitRemove


class Spinner:
    """Animated spinner using charset-appropriate frames."""

    def __init__(self) -> None:
        """Initialize spinner."""
        self._position = 0

    @property
    def frames(self) -> tuple[str, ...]:
        """Get spinner frames from glyphs config."""
        return get_glyphs().spinner_frames

    def next_frame(self) -> str:
        """Get next animation frame.

        Returns:
        The next spinner character in the animation sequence.
        """
        frames = self.frames
        frame = frames[self._position]
        self._position = (self._position + 1) % len(frames)
        return frame

    def current_frame(self) -> str:
        """Get current frame without advancing.

        Returns:
        The current spinner character.
        """
        return self.frames[self._position]

    @property
    def position(self) -> int:
        """Index of the current frame in the animation sequence."""
        return self._position


class LoadingWidget(Static):
    """Animated loading indicator with status text and elapsed time.

    Displays: <spinner> Thinking... (12s · 1.2K tokens)

    Renders as a single Static so elapsed-time ticks do not relayout sibling
    widgets (which caused the spinner to flash on each second boundary).
    """

    DEFAULT_CSS = """
    LoadingWidget {
        height: 1;
        padding: 0 1;
        margin-top: 1;
    }
    """

    def __init__(
        self,
        status: str = "Thinking",
        *,
        turn_start_mono: float | None = None,
        show_interrupt_hint: bool = False,
        hint_extra: str | None = None,
        on_tick: Callable[[], None] | None = None,
        slime_state: SlimeState | None = None,
        animate_slime: bool = True,
    ) -> None:
        """Initialize loading widget.

        Args:
        status: Initial status text to display.
        turn_start_monotonic: Start of the current query/turn (`time.monotonic()`). When
        omitted, the first mount time is used so elapsed still advances monotonically.
        show_interrupt_hint: When `True`, append an esc-to-interrupt hint (off by default).
        hint_extra: Optional hint segment before elapsed time (e.g. `attempt 2/3`).
        on_tick: Optional callback invoked on animation ticks to refresh token display.
        slime_state: Restored slime position (wakes up where it dozed off), or `None`
        to let it start from the left edge of the blank area.
        animate_slime: When `True`, the duet hops on animation ticks (goal turns);
        when `False`, no slimes are rendered at all (idle-row spinners such as the
        daemon-connect wait, where no goal is executing).
        """
        super().__init__()
        self._status = status
        self._animate_slime = animate_slime
        self._spinner = Spinner()
        self._turn_start_mono: float | None = turn_start_mono
        self._show_interrupt_hint = show_interrupt_hint
        self._hint_extra = hint_extra
        self._on_tick = on_tick
        self._resume_status: str | None = None
        self._resume_hint_extra: str | None = None
        self._anim_subscribed: bool = False
        self._clock: AnimationClock | None = None
        self._paused = False
        self._paused_total_elapsed: int = 0
        self._last_rendered_elapsed: int = -1
        self._token_count: int = 0
        self._token_approximate: bool = False
        self._has_laid_out_line: bool = False
        self._last_render_key: tuple[Any, ...] | None = None
        self._duet = SlimeDuet(slime_state)

    @staticmethod
    def _format_token_segment(count: int, *, approximate: bool = False) -> str:
        suffix = "+" if approximate else ""
        return f"{format_token_count(count)}{suffix} tokens"

    @staticmethod
    def _format_status_line(status: str) -> str:
        return f" {status}... "

    def _format_hint_line(self, elapsed_secs: float, *, include_interrupt: bool = False) -> str:
        duration = format_running_elapsed(elapsed_secs)
        segments: list[str] = []
        if self._hint_extra:
            segments.append(self._hint_extra)
        segments.append(duration)
        if self._token_count > 0:
            segments.append(
                self._format_token_segment(self._token_count, approximate=self._token_approximate)
            )
        if include_interrupt:
            segments.append("esc to interrupt")
        # Middot-separated ticking hint (no parentheses): `` · 12s · 1.2K tokens``.
        return " · " + " · ".join(segments)

    def _elapsed_seconds(self) -> float:
        if self._turn_start_mono is None:
            return 0.0
        return float(int(monotonic() - self._turn_start_mono))

    def _render_key(self, *, advance_slime: bool) -> tuple[Any, ...]:
        """Signature of everything the composed line depends on.

        Predicts the post-advance spinner/duet state so a tick that will
        advance the animation never compares equal to the last render.

        Args:
        advance_slime: Whether the next render will advance the animation.
        """
        spinner_pos = (self._spinner.position + 1) % len(self._spinner.frames)
        duet_serial = self._duet.serial + 1
        if not advance_slime:
            spinner_pos = self._spinner.position
            duet_serial = self._duet.serial
        return (
            self._paused,
            spinner_pos,
            duet_serial,
            self._animate_slime,
            self._status,
            self._hint_extra,
            self._show_interrupt_hint,
            int(self._elapsed_seconds()),
            self._paused_total_elapsed,
            self._token_count,
            self._token_approximate,
            self.content_size.width,
        )

    def _build_content(self, *, advance_slime: bool = False) -> Content:
        colors = theme.get_theme_colors(self)
        if self._paused:
            spinner_char = get_glyphs().pause
            status_line = self._format_status_line(self._status)
            paused_duration = format_running_elapsed(float(self._paused_total_elapsed))
            if self._show_interrupt_hint:
                hint_line = f" · paused at {paused_duration} · esc to interrupt"
            else:
                paused_suffix = ""
                if self._token_count > 0:
                    paused_suffix = f" · {self._format_token_segment(self._token_count, approximate=self._token_approximate)}"
                hint_line = f" · paused at {paused_duration}{paused_suffix}"
            spinner_color: str | None = "dim"
        else:
            spinner_char = self._spinner.current_frame()
            status_line = self._format_status_line(self._status)
            hint_line = self._format_hint_line(
                self._elapsed_seconds(), include_interrupt=self._show_interrupt_hint
            )
            spinner_color = None
        prefix = Content.assemble(
            Content.styled(spinner_char, spinner_color or colors.primary),
            Content.styled(status_line, colors.primary),
            Content.styled(hint_line, colors.muted),
        )
        parts: list[Content] = [prefix]
        duet = (
            run_duet_segment(
                self._duet,
                prefix.cell_length,
                self.content_size.width,
                advance=advance_slime,
                seated=self._paused,
            )
            if self._animate_slime
            else None
        )
        if duet is not None:
            role_colors = {
                "hero": colors.success,
                "girl": colors.companion,
                "heart": colors.companion,
            }
            for role, segment in duet.actors:
                parts.append(Content.styled(segment, role_colors[role]))
        return Content.assemble(*parts)

    def _refresh_line(self, *, advance_slime: bool = False) -> None:
        """Repaint the full status line without triggering sibling relayout.

        Skips the repaint entirely when the composed line would be identical
        to the last one (e.g. a status change with no visual delta).

        Args:
        advance_slime: When `True`, move the animation one tick before rendering.
        """
        # First paint must layout so an empty Static does not stay height 0.
        layout = not self._has_laid_out_line
        render_key = self._render_key(advance_slime=advance_slime)
        if not layout and render_key == self._last_render_key:
            return
        content = self._build_content(advance_slime=advance_slime)
        self._last_render_key = render_key
        self.update(content, layout=layout)
        self._has_laid_out_line = True

    def on_mount(self) -> None:
        """Start animation on mount."""
        now = monotonic()
        if self._turn_start_mono is None:
            self._turn_start_mono = now
        self._last_rendered_elapsed = int(self._elapsed_seconds())
        self._refresh_line()
        # Textual reports ``is_mounted=False`` inside ``on_mount``; subscribe unconditionally.
        self._start_animation()

    def on_unmount(self) -> None:
        """Stop the animation when the widget leaves the DOM."""
        self._stop_timer()

    def remove(self) -> AwaitRemove:
        """Stop animation before delegating DOM removal to Textual.

        Returns:
        Awaitable that completes once the widget is removed from the DOM.
        """
        self._stop_timer()
        return super().remove()

    def _stop_timer(self) -> None:
        """Stop the animation subscription."""
        if self._anim_subscribed:
            self._anim_subscribed = False
            if self._clock is not None:
                self._clock.unsubscribe(self)

    def _start_animation(self) -> None:
        """Subscribe to the app animation clock (no mounted check — see `on_mount`)."""
        if self._anim_subscribed:
            return
        self._clock = get_anim_clock(self.app)
        self._clock.subscribe(self, self._update_animation)
        self._anim_subscribed = True

    def _ensure_animation_timer(self) -> None:
        """Subscribe to the app animation clock when mounted and not already running."""
        if not self.is_mounted or self._anim_subscribed:
            return
        self._start_animation()

    def _update_animation(self) -> None:
        """Advance the spinner and repaint the full line."""
        if self._paused:
            return

        elapsed_int = int(self._elapsed_seconds())
        on_screen = self.is_on_screen
        should_refresh = False
        advance_slime = False

        if on_screen:
            self._spinner.next_frame()
            should_refresh = True
            # Only goal turns animate the duet; idle-row spinners (daemon
            # connect wait) advance the spinner but leave the slimes out.
            advance_slime = self._animate_slime
        elif elapsed_int != self._last_rendered_elapsed:
            # Keep elapsed-time ticks alive even when the row is temporarily off-screen.
            should_refresh = True

        if should_refresh:
            self._last_rendered_elapsed = elapsed_int
            if self._on_tick is not None:
                self._on_tick()
            self._refresh_line(advance_slime=advance_slime)

    def set_token_usage(self, count: int, *, approximate: bool = False) -> None:
        """Update the loop token total shown after elapsed time in the hint."""
        self._token_count = max(0, count)
        self._token_approximate = approximate
        if self.is_mounted:
            self._refresh_line()

    def set_status(self, status: str) -> None:
        """Update the status text.

        Args:
        status: New status text
        """
        self._status = status
        if self.is_mounted:
            self._refresh_line()

    def set_animate_slime(self, value: bool) -> None:
        """Toggle duet animation for the current row's lifecycle.

        Args:
        value: `True` on a goal turn (slimes hop), `False` on idle rows
        (no slimes rendered at all).
        """
        if self._animate_slime == value:
            return
        self._animate_slime = value
        if self.is_mounted:
            self._refresh_line()

    def activate_status(
        self,
        status: str,
        *,
        show_interrupt_hint: bool | None = None,
        hint_extra: str | None = None,
    ) -> None:
        """Resume animation (if paused) and set status text.

        A phase-label change is a step boundary — the slime girl starts an
        approach when the duet is wandering.
        """
        self._paused = False
        self._status = status
        self._hint_extra = hint_extra
        if show_interrupt_hint is not None:
            self._show_interrupt_hint = show_interrupt_hint
        self._duet.request_encounter()
        if self.is_mounted:
            self._ensure_animation_timer()
            self._last_rendered_elapsed = int(self._elapsed_seconds())
            self._refresh_line()

    def set_turn_start_mono(self, turn_start: float) -> None:
        """Anchor total elapsed time to the start of the user query (if not already set)."""
        if self._turn_start_mono is None:
            self._turn_start_mono = turn_start

    def reset_turn_start_mono(self, turn_start: float) -> None:
        """Re-anchor elapsed time (e.g. when a goal loop starts)."""
        self._turn_start_mono = turn_start
        if self.is_mounted:
            self._last_rendered_elapsed = int(self._elapsed_seconds())
            self._refresh_line()

    def pause(self, status: str = "Input") -> None:
        """Pause the animation and update status.

        Args:
        status: Status to show while paused
        """
        if not self._paused:
            self._resume_status = self._status
            self._resume_hint_extra = self._hint_extra
        self._paused = True
        now = monotonic()
        if self._turn_start_mono is not None:
            self._paused_total_elapsed = int(now - self._turn_start_mono)
        self._status = status
        self._hint_extra = None
        if self.is_mounted:
            self._refresh_line()

    def resume(self) -> None:
        """Resume the animation, restoring the label active before pause."""
        self._paused = False
        if self._resume_status is not None:
            self._status = self._resume_status
            self._hint_extra = self._resume_hint_extra
            self._resume_status = None
            self._resume_hint_extra = None
        if self.is_mounted:
            self._ensure_animation_timer()
            self._last_rendered_elapsed = int(self._elapsed_seconds())
            self._refresh_line()

    def dormant_duet_state(self) -> SlimeState | None:
        """Snapshot the hero's position so the pair can doze off where it stopped.

        Returns:
        The resting position, or `None` when the duet never ran (animation
        disabled — nothing to hand off to the tip row) or the hero never
        had room to appear on the row.
        """
        if not self._animate_slime:
            return None
        return self._duet.state()

    def stop(self) -> None:
        """Stop the animation (widget will be removed by caller)."""
        self._stop_timer()


class TipRow(Static):
    """Rotating tip / transient notice shown in the thinking row when idle.

    Sits in the same ``#thinking-status`` container as :class:`LoadingWidget`.
    When the loop is inactive (no spinner) the tip is visible; when the loop
    is active the spinner replaces it and this row is hidden by the caller.
    """

    DEFAULT_CSS = """
    TipRow {
        height: 1;
        padding: 0 1;
        margin-top: 1;
    }

    TipRow.notification {
        color: $warning;
        text-style: bold;
    }
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the tip row with no content."""
        super().__init__(*args, **kwargs)
        self._is_notification = False
        self._tip_text: str = ""
        self._slime_state: SlimeState | None = None
        """Sleeping-slime resting position, or `None` while the slime is away."""

    def display_sleeping_duet(self, state: SlimeState | None) -> None:
        """Park the sleeping slime pair on the tip row (or clear it with `None`).

        Args:
        state: Resting position captured when the loop ended, or `None`.
        """
        self._slime_state = state
        self._refresh_content()

    def take_slime_state(self) -> SlimeState | None:
        """Hand the sleeping slime back to a starting loop, clearing it here.

        Returns:
        The resting position, or `None` when no slime was sleeping here.
        """
        state, self._slime_state = self._slime_state, None
        self._refresh_content()
        return state

    def on_resize(self, event: events.Resize) -> None:
        """Repaint so the sleeping slime tracks width changes."""
        self._refresh_content()

    def on_show(self, event: events.Show) -> None:
        """Repaint when the row becomes visible again.

        While hidden the row reports ``content_size.width == 0``, so the
        sleeping-duet handoff (which arrives while the spinner owns the row)
        renders without the pair. The show-time repaint lays the pair out
        against the real width.
        """
        self._refresh_content()

    def _render_tip(self, text: str) -> Content:
        colors = theme.get_theme_colors(self)
        prefix = Content.styled("💡 ", colors.muted)
        body = Content.styled(text, colors.muted)
        return Content.assemble(prefix, body)

    def _render_notice(self, text: str) -> Content:
        colors = theme.get_theme_colors(self)
        prefix = Content.styled("⚠ ", colors.warning)
        body = Content.styled(text, colors.warning)
        return Content.assemble(prefix, body)

    def _sleeping_pair_overflow(self, prefix_cells: int) -> int:
        """Columns the prefix must yield for the sleeping pair, 0 when it fits.

        Args:
        prefix_cells: Display width of the rendered tip/notice text.
        """
        pair_cells = len(SLEEP_SPRITE) + 1 + len(GIRL_SLEEP_SPRITE)
        # The pair starts one cell after the prefix (see `sleeping_duet_segment`).
        return max(0, prefix_cells + 1 + pair_cells - self.content_size.width)

    def _refresh_content(self) -> None:
        """Re-render the stored tip/notice text, styled only when mounted."""
        if not self.is_mounted:
            return
        text = self._tip_text
        colors = theme.get_theme_colors(self)
        if not text:
            body: Content = Content("")
            prefix_cells = 0
        else:
            body = self._render_notice(text) if self._is_notification else self._render_tip(text)
            prefix_cells = body.cell_length
        if self._slime_state is not None:
            overflow = self._sleeping_pair_overflow(prefix_cells)
            if not self._is_notification and overflow > 0:
                # Decorative tips yield room for the sleeping pair (ASCII text
                # truncated with an ellipsis); notices keep their full text and
                # the pair waits off-row.
                keep = len(text) - overflow - 1
                if keep > 0:
                    text = text[:keep].rstrip() + "…"
                    body = self._render_tip(text)
                    prefix_cells = body.cell_length
            sleeping = sleeping_duet_segment(
                self._slime_state, prefix_cells, self.content_size.width
            )
            for _role, segment in sleeping.actors if sleeping is not None else ():
                body = Content.assemble(body, Content.styled(segment, colors.muted))
        self.update(body)

    def on_mount(self) -> None:
        """Render the initial tip content once the widget is in the DOM."""
        self._refresh_content()

    def set_tip(self, text: str) -> None:
        """Show a default rotating tip (muted, non-bold)."""
        self._is_notification = False
        self.remove_class("notification")
        self._tip_text = (text or "").strip()
        self._refresh_content()

    def set_notification(self, text: str) -> None:
        """Show a transient notice (warning-colored, bold)."""
        self._is_notification = True
        self.add_class("notification")
        self._tip_text = (text or "").strip()
        self._refresh_content()
