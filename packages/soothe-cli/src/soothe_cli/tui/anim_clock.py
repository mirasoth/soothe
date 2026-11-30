"""Single app-level animation clock for TUI widget animations.

Widgets used to start one ``set_interval`` timer each (loading row, cognition
step cards, assistant dot, plan quick-view overlay), so an idle TUI woke the
UI thread once per widget every tick. The clock fans a single Textual timer
out to every subscribed callback and stops the timer when the last
subscriber leaves.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable

    from textual.timer import Timer

ANIMATION_INTERVAL_SECONDS: Final = 0.2
"""Shared cadence for all widget animations (5 fps)."""


class AnimationClock:
    """One Textual timer fanning ticks out to per-widget callbacks.

    Subscribers hold strong references and MUST unsubscribe when their
    animation stops or the widget leaves the DOM (every current consumer
    already has a stop path); a subscriber that forgets keeps receiving
    ticks, so its callback must stay safe on an unmounted widget.
    Callbacks are invoked synchronously in timer context, matching the
    previous per-widget ``set_interval`` semantics.
    """

    def __init__(self, app: object) -> None:
        """Create a clock bound to one Textual app.

        Args:
        app: The app instance owning the underlying timer.
        """
        self._app = app
        self._timer: Timer | None = None
        self._callbacks: dict[int, Callable[[], None]] = {}

    def subscribe(self, owner: object, callback: Callable[[], None]) -> None:
        """Start receiving ticks for `owner` (idempotent per owner).

        Args:
        owner: Widget (or any object) the subscription belongs to.
        callback: Called on every tick while subscribed.
        """
        self._callbacks[id(owner)] = callback
        self._ensure_timer()

    def unsubscribe(self, owner: object) -> None:
        """Stop receiving ticks for `owner` (no-op when not subscribed)."""
        self._callbacks.pop(id(owner), None)
        if not self._callbacks:
            self._stop_timer()

    def _ensure_timer(self) -> None:
        if self._timer is None:
            self._timer = self._app.set_interval(  # type: ignore[attr-defined]
                ANIMATION_INTERVAL_SECONDS, self._tick
            )

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _tick(self) -> None:
        for callback in list(self._callbacks.values()):
            callback()


def get_anim_clock(app: object) -> AnimationClock:
    """Return the animation clock for `app`, creating it lazily.

    Args:
    app: A Textual app (or anything exposing ``set_interval``).

    Returns:
    The app's clock; one instance per app for the app's lifetime.
    """
    clock: AnimationClock | None = getattr(app, "_anim_clock", None)
    if clock is None:
        clock = AnimationClock(app)
        app._anim_clock = clock  # type: ignore[attr-defined]
    return clock
