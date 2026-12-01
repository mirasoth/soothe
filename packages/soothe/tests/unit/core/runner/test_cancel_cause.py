"""Tests for ``CancelledError`` origin classification (user cancel vs stream abort)."""

from __future__ import annotations

import asyncio

from soothe.runner.cancel_cause import STREAM_ABORTED, USER_CANCELLED, classify_cancellation


def _cancelled_with_context(root: BaseException) -> asyncio.CancelledError:
    """Build a CancelledError whose implicit ``__context__`` is ``root``.

    The implicit context is only stamped when the second exception is
    *raised* while the first is being handled — constructing it does nothing.
    """

    def _raise_and_capture() -> asyncio.CancelledError:
        try:
            raise root
        except BaseException:
            try:
                raise asyncio.CancelledError
            except asyncio.CancelledError as captured:
                return captured

    return _raise_and_capture()


def test_bare_cooperative_cancel_is_user_cancelled() -> None:
    assert classify_cancellation(asyncio.CancelledError()) == USER_CANCELLED


def test_systemexit_in_context_is_stream_aborted() -> None:
    """The 2026-12-01 incident shape: snippet ``sys.exit`` leaked into the loop."""
    cancelled = _cancelled_with_context(SystemExit(1))
    assert classify_cancellation(cancelled) == STREAM_ABORTED


def test_keyboardinterrupt_in_context_is_stream_aborted() -> None:
    cancelled = _cancelled_with_context(KeyboardInterrupt())
    assert classify_cancellation(cancelled) == STREAM_ABORTED


def test_explicit_cause_chain_is_stream_aborted() -> None:
    cancelled = asyncio.CancelledError()
    cancelled.__cause__ = SystemExit(2)
    assert classify_cancellation(cancelled) == STREAM_ABORTED


def test_nested_context_chain_is_walked() -> None:
    inner = _cancelled_with_context(SystemExit(1))
    outer = _cancelled_with_context(ValueError("wrapped"))
    outer.__context__ = inner
    assert classify_cancellation(outer) == STREAM_ABORTED


def test_unrelated_context_stays_user_cancelled() -> None:
    """A cooperative cancel racing a tool error is still a user cancel."""
    cancelled = _cancelled_with_context(ValueError("tool failure"))
    assert classify_cancellation(cancelled) == USER_CANCELLED


def test_context_cycle_terminates() -> None:
    a, b = asyncio.CancelledError(), asyncio.CancelledError()
    a.__context__ = b
    b.__context__ = a
    assert classify_cancellation(a) == USER_CANCELLED
