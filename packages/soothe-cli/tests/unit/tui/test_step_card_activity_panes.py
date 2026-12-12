"""Step card activity panes (embedded windows) — layout and density rules.

Covers:
    - Color-coded pane headers carry counters.
    - Consecutive identical tool calls collapse into `×N`.
    - Panes always stack in one vertical column (todo → thinking → tools →
      files) at every width — no side-by-side grid.
    - Failures are counted in the tools pane header.
    - Rows are flat (no deeper indentation than the pane header) with a
      right-aligned meta column.
    - Narrow terminals switch to a compact layout (short headers, fewer
      preview rows, no decorative rules or blank separators).
"""

from __future__ import annotations

import pytest

from soothe_cli.display import theme
from soothe_cli.settings import get_glyphs
from soothe_cli.tui.widgets.messages.cognition_step_activity import (
    StepActivityTree,
    StepRowClassifier,
    StepToolRow,
)

COLORS = theme.DARK_COLORS
G = get_glyphs()

TOOLS_HEADER = "TOOL CALLS"
COMPACT_TOOLS_HEADER = "TOOLS"
TODO_HEADER = "TODO"
FILES_HEADER = "WORKSPACE CHANGES"
THINKING_HEADER = "ACTIVITY"


def _tool(
    call_id: str,
    name: str,
    args: dict,
    phase: str = "success",
    **kwargs: object,
) -> StepToolRow:
    return StepToolRow(
        tool_call_id=call_id,
        tool_name=name,
        args=args,
        phase=phase,
        **kwargs,  # type: ignore[arg-type]
    )


def _render(rows: list[StepToolRow], **kwargs: object) -> str:
    index = StepRowClassifier.build("STEP-01", rows)
    content = StepActivityTree.render(
        step_id="STEP-01",
        step_status="running",
        index=index,
        subagent_notes=[],
        subagent_notes_by_task={},
        spinner_position=0,
        colors=COLORS,
        g=G,
        **kwargs,  # type: ignore[arg-type]
    )
    return content.plain


# ---------------------------------------------------------------------------
# Pane headers
# ---------------------------------------------------------------------------


def test_pane_headers_replace_section_tree() -> None:
    """Panes are labeled windows, not `Tool-use` / `To-do` sections."""
    text = _render(
        [_tool("c0", "grep", {"pattern": "jev"})],
        todos=[{"content": "verify", "status": "pending"}],
        reasoning="thinking out loud",
    )
    assert TOOLS_HEADER in text
    assert TODO_HEADER in text
    assert THINKING_HEADER in text
    assert "Tool-use" not in text
    assert "To-do" not in text


def test_pane_labels_follow_reading_order() -> None:
    """Panes stack in the fixed reading order, unnumbered."""
    text = _render(
        [_tool("c0", "grep", {"pattern": "jev"})],
        todos=[{"content": "verify", "status": "pending"}],
        reasoning="thinking out loud",
    )
    headers = [
        ln.strip()
        for ln in text.splitlines()
        if any(h in ln for h in (TODO_HEADER, THINKING_HEADER, TOOLS_HEADER, FILES_HEADER))
    ]
    assert len(headers) == 3
    assert [h.removeprefix("──── ").split(" ─")[0] for h in headers] == [
        "TODO",
        "ACTIVITY",
        TOOLS_HEADER,
    ]


def test_pane_header_label_is_bold_and_accent_colored() -> None:
    """Section names get their pane accent; the filler rule stays dim."""
    from soothe_cli.tui.widgets.messages.cognition_step_activity import _pane_header_line

    line = _pane_header_line("tools", "2 calls", color=COLORS.secondary, width=60, g=G)
    assert line.segs[1] == (TOOLS_HEADER, f"bold {COLORS.secondary}")
    assert line.segs[0][1] == theme.SECONDARY_TEXT_STYLE
    assert line.meta == [("2 calls", f"bold {COLORS.secondary}")]


def test_pane_header_carries_the_row_counter() -> None:
    """The header line doubles as the information bar (`TOOL CALLS ── 2 calls`)."""
    text = _render([_tool(f"c{i}", "grep", {"pattern": f"p{i}"}) for i in range(2)])
    header = next(ln for ln in text.splitlines() if TOOLS_HEADER in ln)
    assert header.rstrip().endswith("2 calls")


def test_pane_header_counts_failures() -> None:
    """Failures show as a counted segment on the tools pane header."""
    text = _render(
        [
            _tool("c0", "grep", {"pattern": "jev"}),
            _tool("c1", "glob", {"pattern": "**/jev/**"}, phase="error", output="no match"),
        ]
    )
    header = next(ln for ln in text.splitlines() if TOOLS_HEADER in ln)
    assert header.rstrip().endswith("2 calls · 1 failed")


# ---------------------------------------------------------------------------
# Density: aggregation and flat rows
# ---------------------------------------------------------------------------


def test_consecutive_identical_calls_collapse_to_xn() -> None:
    """A burst of identical calls costs one row, tagged `×3`."""
    rows = [
        _tool(f"c{i}", "grep", {"pattern": "jev", "output_mode": "files_with_matches"})
        for i in range(3)
    ]
    text = _render(rows)
    assert "×3" in text
    assert text.count("Grep(") == 1


def test_rows_are_flat_with_right_aligned_meta() -> None:
    """Duration sits in the meta column; rows share one indentation level."""
    text = _render([_tool("c0", "grep", {"pattern": "jev"}, duration_ms=600)], max_cols=96)
    row = next(ln for ln in text.splitlines() if "Grep(" in ln)
    assert row.startswith("  ") and not row.startswith("   ")
    assert "600ms" in row


def test_overflow_collapse_is_first_line_of_tools_area() -> None:
    """Historical tool calls collapse above the preview, not below it.

    The `+N more tools` line is the first row of the tools pane so the newest
    tool rows sit at the bottom; a trailing footer would wrongly imply new
    calls are hidden.
    """
    text = _render(
        [_tool(f"c{i}", "grep", {"pattern": f"p{i}"}) for i in range(6)],
        preview_limit=2,
    )
    assert "+4 more tools" in text
    lines = text.splitlines()
    header_idx = next(i for i, ln in enumerate(lines) if TOOLS_HEADER in ln)
    collapse_idx = next(i for i, ln in enumerate(lines) if "+4 more tools" in ln)
    shown_rows = [i for i, ln in enumerate(lines) if "Grep(" in ln]
    # The collapse line leads the pane (immediately after its header) and every
    # visible tool row is below it.
    assert collapse_idx == header_idx + 1
    assert shown_rows
    assert all(i > collapse_idx for i in shown_rows)


def test_todo_pane_shows_all_items_without_overflow() -> None:
    """Every todo item renders — the pane is the step's progress readout.

    Live progress must never hide behind a `+N more` overflow row: an agent
    mid-way through a long list would otherwise look stalled.
    """
    todos = [
        {"content": f"task-{i}", "status": "success" if i < 3 else "pending"} for i in range(7)
    ]
    text = _render([], todos=todos)
    assert "+3 more" not in text
    for i in range(7):
        assert f"task-{i}" in text


# ---------------------------------------------------------------------------
# Layout: two columns vs stacked + chip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cols", [80, 96, 120, 160, None])
def test_panes_stack_in_one_column_at_every_width(cols: int | None) -> None:
    """One vertical column: each pane header owns its own line, in order."""
    text = _render(
        [
            _tool("c0", "grep", {"pattern": "jev"}),
            _tool("c1", "write_file", {"file_path": "a.py", "content": "x\ny"}),
        ],
        todos=[{"content": "verify", "status": "pending"}],
        reasoning="draft thought",
        max_cols=cols,
    )
    lines = text.splitlines()
    header_lines = [
        i
        for i, ln in enumerate(lines)
        if TOOLS_HEADER in ln or TODO_HEADER in ln or FILES_HEADER in ln or THINKING_HEADER in ln
    ]
    # Four panes, four header lines, each on its own row (never side by side).
    assert len(header_lines) == 4
    assert TODO_HEADER in lines[header_lines[0]]
    assert THINKING_HEADER in lines[header_lines[1]]
    assert TOOLS_HEADER in lines[header_lines[2]]
    assert FILES_HEADER in lines[header_lines[3]]


def test_adjacent_panes_are_separated_by_a_blank_line() -> None:
    """Stacked panes get one blank line between them so each window reads
    as its own block."""
    text = _render(
        [
            _tool("c0", "grep", {"pattern": "jev"}),
            _tool("c1", "write_file", {"file_path": "a.py", "content": "x\ny"}),
        ],
        todos=[{"content": "verify", "status": "pending"}],
        reasoning="draft thought",
    )
    lines = text.splitlines()
    header_idx = [
        i
        for i, ln in enumerate(lines)
        if TOOLS_HEADER in ln or TODO_HEADER in ln or FILES_HEADER in ln or THINKING_HEADER in ln
    ]
    assert len(header_idx) == 4
    # Every pane — including the first — is preceded by a blank line.
    assert header_idx[0] >= 1
    assert not lines[header_idx[0] - 1].strip()
    for before, after in zip(header_idx, header_idx[1:]):
        # The blank separator sits immediately before the next pane header;
        # pane body rows may occupy the lines between them.
        assert after - before >= 2
        assert not lines[after - 1].strip()


def test_unknown_width_keeps_full_panes() -> None:
    """`max_cols=None` (unmounted / pure render) shows every pane stacked."""
    rows = [
        _tool("c0", "grep", {"pattern": "jev"}),
        _tool("c1", "write_file", {"file_path": "a.py", "content": "x\ny"}),
    ]
    text = _render(rows, reasoning="draft thought")
    assert TOOLS_HEADER in text
    assert FILES_HEADER in text
    assert THINKING_HEADER in text


def test_lines_fit_the_width_budget() -> None:
    text = _render(
        [
            _tool("c0", "run", {"command": "grep -rni 'jev' --include=*.py src/" * 6}),
            _tool("c1", "write_file", {"file_path": "a" * 200, "content": "x"}),
        ],
        reasoning="y" * 300,
        max_cols=100,
    )
    for line in text.splitlines():
        assert len(line) <= 100


# ---------------------------------------------------------------------------
# Compact layout for narrow terminals (phone / Termius)
# ---------------------------------------------------------------------------


def _compact_render(**kwargs: object) -> str:
    return _render(
        [
            _tool("c0", "grep", {"pattern": "jev"}),
            _tool("c1", "write_file", {"file_path": "a.py", "content": "x\ny"}),
        ],
        todos=[{"content": "verify", "status": "pending"}],
        reasoning="draft thought",
        max_cols=40,
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("cols", [32, 40, 50, 59])
def test_compact_headers_drop_the_lead_rule_and_short_labels(cols: int) -> None:
    """Narrow headers keep content, not decorative rule characters."""
    text = _render(
        [_tool("c0", "grep", {"pattern": "jev"})],
        todos=[{"content": "verify", "status": "pending"}],
        max_cols=cols,
    )
    lines = text.splitlines()
    assert lines[0].startswith("TODO ")
    assert "──── TODO" not in text  # no lead rule before the label
    assert "completed ·" not in text
    assert "0 done" in text
    tools_header = next(ln for ln in lines if ln.startswith(COMPACT_TOOLS_HEADER + " "))
    assert tools_header.rstrip().endswith("1 calls")
    assert TOOLS_HEADER not in text  # narrow cards keep the short label
    assert all(len(ln) <= cols for ln in lines)


def test_compact_files_pane_uses_short_label() -> None:
    """`WORKSPACE CHANGES` becomes `FILES` so the narrow header stays useful."""
    text = _compact_render()
    assert "FILES " in text
    assert FILES_HEADER not in text
    assert "3 files" not in text  # compact counter keeps the leading number


def test_compact_layout_drops_blank_separators_and_leading_blank() -> None:
    """Every row of a compact card carries content."""
    text = _compact_render()
    lines = text.splitlines()
    assert lines and lines[0].startswith("TODO ")
    assert all(ln.strip() for ln in lines)


def test_compact_layout_keeps_pane_reading_order() -> None:
    """Compact cards still stack todo → thinking → tools → files."""
    lines = _compact_render().splitlines()
    headers = [ln.split(" ")[0] for ln in lines if " " in ln and ln.split(" ")[0].isupper()]
    assert headers == ["TODO", "ACTIVITY", COMPACT_TOOLS_HEADER, "FILES"]


def test_compact_preview_caps_reduce_rows() -> None:
    """Narrow terminals show fewer tool and file rows, with an overflow line."""
    rows = [_tool(f"c{i}", "grep", {"pattern": f"p{i}"}) for i in range(6)]
    text = _render(rows, max_cols=40)
    assert "+3 more tools" in text
    assert text.count("Grep(") == 3


def test_compact_reasoning_window_is_shorter() -> None:
    """The thinking window shows fewer rows so the card stays scannable."""
    lines = [f"thought-{i}" for i in range(12)]
    text = _render([], reasoning="\n".join(lines), max_cols=40)
    shown = [ln for ln in text.splitlines() if "thought-" in ln]
    assert len(shown) == 6
    assert "thought-11" in text
    assert "thought-5" not in text


@pytest.mark.parametrize("cols", [60, 80, 96, None])
def test_wide_layout_keeps_full_chrome(cols: int | None) -> None:
    """At/above the threshold the original header and separators remain."""
    text = _render(
        [_tool("c0", "grep", {"pattern": "jev"})],
        todos=[{"content": "verify", "status": "pending"}],
        max_cols=cols,
    )
    assert "──── TODO " in text
    assert f"──── {TOOLS_HEADER} " in text
    assert "0 completed ·" in text
    assert text.startswith("\n")


def test_compact_header_fits_extremely_narrow_width() -> None:
    """Even a 12-column budget never wraps or overflows the header."""
    text = _render([_tool("c0", "grep", {"pattern": "jev"})], max_cols=12)
    for ln in text.splitlines():
        assert len(ln) <= 12
