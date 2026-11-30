"""App-level animation clock: subscription lifecycle and fan-out."""

from __future__ import annotations

from soothe_cli.tui.anim_clock import (
    ANIMATION_INTERVAL_SECONDS,
    AnimationClock,
    get_anim_clock,
)


class _FakeTimer:
    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


class _FakeApp:
    """Records the single timer the clock is allowed to start."""

    def __init__(self) -> None:
        self.timer: _FakeTimer | None = None
        self.tick: object = None

    def set_interval(self, interval: float, callback: object) -> _FakeTimer:
        self.timer = _FakeTimer()
        self.tick = callback
        return self.timer


def test_subscribe_starts_single_timer_at_shared_cadence() -> None:
    """The first subscription starts exactly one timer at the shared cadence."""
    app = _FakeApp()
    clock = AnimationClock(app)
    calls: list[str] = []
    clock.subscribe("a", lambda: calls.append("a"))
    assert app.timer is not None and not app.timer.stopped
    assert app.tick is not None
    app.tick()  # type: ignore[operator]
    assert calls == ["a"]
    assert ANIMATION_INTERVAL_SECONDS == 0.2


def test_subscribe_is_idempotent_per_owner() -> None:
    """Re-subscribing the same owner replaces its callback instead of doubling it."""
    app = _FakeApp()
    clock = AnimationClock(app)
    calls: list[str] = []
    clock.subscribe("a", lambda: calls.append("first"))
    clock.subscribe("a", lambda: calls.append("second"))
    assert app.tick is not None
    app.tick()  # type: ignore[operator]
    assert calls == ["second"]


def test_unsubscribe_stops_timer_when_last_leaves() -> None:
    """The clock stops its timer once no subscribers remain."""
    app = _FakeApp()
    clock = AnimationClock(app)
    clock.subscribe("a", lambda: None)
    clock.unsubscribe("a")
    assert app.timer is not None and app.timer.stopped


def test_unsubscribe_keeps_timer_while_other_subscribers_remain() -> None:
    """Remaining subscribers keep receiving ticks after another one leaves."""
    app = _FakeApp()
    clock = AnimationClock(app)
    calls: list[str] = []
    clock.subscribe("a", lambda: calls.append("a"))
    clock.subscribe("b", lambda: calls.append("b"))
    clock.unsubscribe("a")
    assert app.tick is not None
    app.tick()  # type: ignore[operator]
    assert calls == ["b"]
    assert app.timer is not None and not app.timer.stopped


def test_unsubscribe_unknown_owner_is_noop() -> None:
    """Unsubscribing something never subscribed does not touch the timer."""
    app = _FakeApp()
    clock = AnimationClock(app)
    clock.subscribe("a", lambda: None)
    clock.unsubscribe("never-subscribed")
    assert app.timer is not None and not app.timer.stopped


def test_get_anim_clock_is_one_instance_per_app() -> None:
    """`get_anim_clock` lazily creates and reuses one clock per app object."""
    app = _FakeApp()
    clock = get_anim_clock(app)
    assert get_anim_clock(app) is clock
    other = _FakeApp()
    assert get_anim_clock(other) is not clock
