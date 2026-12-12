"""Pure step-card activity module: row classification and stats (RFC-628)."""

from __future__ import annotations

from soothe_cli.tui.widgets.messages.cognition_step_activity import (
    StepRowClassifier,
    StepToolRow,
    count_distinct_tool_call_ids,
    has_task_activity_body,
    row_counts_for_main_tools,
    row_counts_for_step_tool_total,
    stats_title_suffix,
    task_delegation_dedupe_key,
)


def _row(
    tool_call_id: str,
    *,
    tool_name: str = "grep",
    is_task_row: bool = False,
    parent: str | None = None,
) -> StepToolRow:
    return StepToolRow(
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        args={},
        phase="pending",
        parent_tool_call_id=parent,
        is_task_row=is_task_row,
    )


def test_classifier_splits_main_and_task_delegations() -> None:
    """Classifier keeps subgraph tools under children_by_task for counting."""
    rows = [
        _row("ABC_01:s:grep:0"),
        _row(
            "ABC_01:s:task:0",
            tool_name="task",
            is_task_row=True,
        ),
        _row("ABC_01:t0:glob:1", tool_name="glob", parent="ABC_01:s:task:0"),
        _row("ABC_01:t1:ls:2", tool_name="ls"),
    ]
    index = StepRowClassifier.build("ABC-01", rows)
    # Main tools: only type 's' non-task rows
    assert len(index.main_tools) == 1
    assert index.main_tools[0].tool_call_id == "ABC_01:s:grep:0"
    # Task delegations: step-level task rows
    assert len(index.task_delegations) == 1
    key = task_delegation_dedupe_key(index.task_delegations[0], "ABC-01")
    assert key in index.children_by_task
    assert len(index.children_by_task[key]) == 1
    assert index.children_by_task[key][0].tool_call_id == "ABC_01:t0:glob:1"


def test_stats_title_suffix_uses_total_tool_count() -> None:
    rows = [
        _row("ABC_01:s:grep:0"),
        _row("ABC_01:s:task:0", tool_name="task", is_task_row=True),
        _row("ABC_01:t0:glob:1", tool_name="glob", parent="ABC_01:s:task:0"),
    ]
    index = StepRowClassifier.build("ABC-01", rows)
    assert index.main_tool_count == 1
    assert index.total_tool_count == 2
    assert index.task_delegation_count == 1
    assert stats_title_suffix(index) == " · 2 tools, 1 task"


def test_row_counts_for_step_tool_total_excludes_task_parented_fallback() -> None:
    fallback_subgraph = _row(
        "call_opaque_1",
        tool_name="grep",
        parent="ABC_01:s:task:0",
    )
    assert row_counts_for_step_tool_total(fallback_subgraph, "ABC-01") is False


def test_row_counts_for_main_tools_excludes_subgraph() -> None:
    main = _row("ABC_01:s:grep:0")
    subgraph = _row("ABC_01:t0:glob:0", tool_name="glob")
    assert row_counts_for_main_tools(main, "ABC-01") is True
    assert row_counts_for_main_tools(subgraph, "ABC-01") is False


def test_has_task_activity_body_from_main_tools_only() -> None:
    index = StepRowClassifier.build("ABC-01", [_row("ABC_01:s:grep:0")])
    assert has_task_activity_body(index, [], {}) is True


def test_count_distinct_tool_call_ids_dedupes() -> None:
    rows = [_row("ABC_01:s:grep:0"), _row("ABC_01:s:grep:0")]
    assert count_distinct_tool_call_ids(rows) == 1


def test_step_activity_tree_shows_collapsed_tool_overflow() -> None:
    """Step card collapses historical tool calls on the first tools-area line."""
    from types import SimpleNamespace

    from soothe_cli.tui.widgets.messages.cognition_step_activity import StepActivityTree

    rows = [_row(f"ABC_01:s:grep:{i}") for i in range(5)]
    index = StepRowClassifier.build("ABC-01", rows)
    g = SimpleNamespace(
        output_prefix="→",
        checkmark="✓",
        error="✗",
        circle_empty="○",
        spinner_frames=["|"],
        box_horizontal="-",
        bullet="•",
        expand="▶",
        warning="!",
    )
    colors = SimpleNamespace(
        cognition="c",
        error="e",
        muted="m",
        foreground="f",
        accent="a",
        success="s",
        secondary="p",
        primary="b",
        warning="w",
        card_border="b",
    )
    content = StepActivityTree.render(
        step_id="ABC-01",
        step_status="running",
        index=index,
        subagent_notes=[],
        subagent_notes_by_task={},
        spinner_position=0,
        colors=colors,
        g=g,
        preview_limit=1,
    )
    text = str(content)
    assert "+4 more tools" in text
    # The collapse line is the first row of the tools pane, ahead of the one
    # visible (newest) tool row.
    assert text.index("+4 more tools") < text.index("Grep")


def test_completed_footer_uses_dim_style_like_tool_activity() -> None:
    """Completed footer matches subdued tool-activity tone, not semantic green."""
    from types import SimpleNamespace

    from soothe_cli.display import theme
    from soothe_cli.tui.widgets.messages.cognition_step_activity import StepCardStatusLine

    colors = SimpleNamespace(card_error="#ff0000")
    content = StepCardStatusLine.footer_completed(
        gutter="⎿ ",
        icon="✓",
        head="Completed (1.2s)",
        suffix=" · 3 tools · 12,345 tokens",
        success=True,
        colors=colors,
    )
    assert content.spans[0].style == theme.SECONDARY_TEXT_STYLE
    assert content.spans[1].style == theme.SECONDARY_TEXT_STYLE
    assert "12,345 tokens" in content.plain
