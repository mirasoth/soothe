"""Tests for ``format_token_count`` semantic token formatting."""

from __future__ import annotations

import pytest

from soothe_cli.runtime.state.session_stats import format_token_count


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (0, "0"),
        (1, "1"),
        (500, "500"),
        (999, "999"),
        (1000, "1.0K"),
        (1250, "1.2K"),
        (12500, "12.5K"),
        (999999, "1.0M"),
        (1_000_000, "1.0M"),
        (3_814_900, "3.8M"),
        (2_500_000, "2.5M"),
        (10_000_000, "10.0M"),
    ],
)
def test_format_token_count(count: int, expected: str) -> None:
    assert format_token_count(count) == expected


def test_format_token_count_millions_not_k() -> None:
    """Values ≥ 1M must render with M suffix, never as large K values."""
    assert format_token_count(3_814_900) == "3.8M"
    assert "K" not in format_token_count(3_814_900)
