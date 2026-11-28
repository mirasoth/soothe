"""Tests for soothe_cli.runtime.presentation.duration_format."""

from __future__ import annotations

from soothe_cli.runtime.presentation.duration_format import (
    format_duration_ms,
    format_running_elapsed,
)


def test_format_duration_ms_subsecond() -> None:
    assert format_duration_ms(0) == "0ms"
    assert format_duration_ms(12) == "12ms"
    assert format_duration_ms(999) == "999ms"


def test_format_duration_ms_seconds_and_longer() -> None:
    assert format_duration_ms(1000) == "1s"
    assert format_duration_ms(1500) == "1.5s"
    assert format_duration_ms(65_000) == "1m 5s"


def test_format_duration_ms_negative_treated_as_zero() -> None:
    assert format_duration_ms(-10) == "0ms"


def test_format_running_elapsed_uses_whole_seconds() -> None:
    assert format_running_elapsed(20.4) == "20s"
    assert format_running_elapsed(65.9) == "1:05"


def test_format_running_elapsed_clock_style() -> None:
    """Running timers use mm:ss clock form from one minute; hh:mm:ss for hours."""
    assert format_running_elapsed(0) == "0s"
    assert format_running_elapsed(59.9) == "59s"
    assert format_running_elapsed(60) == "1:00"
    assert format_running_elapsed(670) == "11:10"
    assert format_running_elapsed(4261) == "01:11:01"


def test_format_running_elapsed_negative_treated_as_zero() -> None:
    assert format_running_elapsed(-5) == "0s"
