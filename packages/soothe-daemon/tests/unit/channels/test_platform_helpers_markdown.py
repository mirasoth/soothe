"""Characterization nails for the shared markdown strip/table helpers."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from soothe_daemon.channels.platform_helpers import (
    render_markdown_table,
    strip_markdown_block,
    strip_markdown_inline,
)


def test_strip_markdown_inline_matches_table_cell_contract() -> None:
    assert strip_markdown_inline("**bold** __u__ ~~s~~ `code`") == "bold u s code"


def test_strip_markdown_block_matches_streaming_preview_contract() -> None:
    text = "# Title\n> quote\n- item\n1. one\n```py\nx=1\n```\n[a](http://x)"
    assert strip_markdown_block(text) == "Title\nquote\n• item\n1. one\nx=1\n\na"


@pytest.mark.parametrize("stripper", [strip_markdown_inline])
def test_render_table_aligns_cjk_and_strips_inline(
    stripper: Callable[[str], str],
) -> None:
    lines = ["| A | **B** |", "| --- | --- |", "| 中文 | x |"]
    assert render_markdown_table(lines, stripper) == "A     B\n────  ─\n中文  x"


def test_render_table_without_separator_returns_input() -> None:
    lines = ["| A | B |", "| 1 | 2 |"]
    assert render_markdown_table(lines) == "| A | B |\n| 1 | 2 |"
