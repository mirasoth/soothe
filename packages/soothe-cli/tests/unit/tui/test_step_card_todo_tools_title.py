"""step card To-do/Tool-use sections and compact title meta."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from soothe_cli.display import theme
from soothe_cli.tui.widgets.messages import CognitionStepMessage
from soothe_cli.tui.widgets.messages.cognition_step_activity import (
    compact_step_title_meta,
    normalize_todo_items,
)


def _mock_theme_colors() -> MagicMock:
    colors = MagicMock()
    colors.warning = "#ff0000"
    colors.cognition = "#00ff00"
    colors.foreground = "#000000"
    colors.muted = "#888888"
    colors.error = "#ff0000"
    colors.primary = "#0000ff"
    colors.success = "#00ff00"
    return colors


def _plain(content: object) -> str:
    if hasattr(content, "plain"):
        return content.plain
    return str(content)


def test_compact_step_title_meta_counts_and_tokens() -> None:
    meta = compact_step_title_meta(
        elapsed_secs=45,
        tool_count=12,
        task_count=1,
        input_tokens=8100,
        output_tokens=2000,
        format_token=lambda n: f"{n / 1000:.1f}K" if n >= 1000 else str(n),
    )
    assert meta == " · 45s · 12/1 · ↑8.1K ↓2.0K"


def test_compact_step_title_meta_retry_segment() -> None:
    """In-flight retry renders as a middot segment right after elapsed time."""
    meta = compact_step_title_meta(
        elapsed_secs=45,
        tool_count=12,
        task_count=0,
        retry_attempt=2,
        retry_max=5,
    )
    assert meta == " · 45s · ↻ retry 2/5 · 12/0"


def test_compact_step_title_meta_retry_without_max() -> None:
    meta = compact_step_title_meta(
        elapsed_secs=1,
        tool_count=0,
        task_count=0,
        retry_attempt=3,
        retry_max=0,
    )
    assert meta == " · 1s · ↻ retry 3/?"


def test_compact_step_title_meta_retry_zero_is_hidden() -> None:
    meta = compact_step_title_meta(elapsed_secs=45, tool_count=12, task_count=0)
    assert meta == " · 45s · 12/0"


def test_compact_step_title_meta_narrow_width_drops_tokens_and_context() -> None:
    """Compact width keeps elapsed/count/retry so the description stays readable."""
    meta = compact_step_title_meta(
        elapsed_secs=45,
        tool_count=12,
        task_count=1,
        input_tokens=8100,
        output_tokens=2000,
        format_token=lambda n: f"{n / 1000:.1f}K" if n >= 1000 else str(n),
        context_pct=0.42,
        retry_attempt=2,
        retry_max=5,
        compact=True,
    )
    assert meta == " · 45s · ↻ retry 2/5 · 12/1"
    assert "8.1K" not in meta
    assert "ctx" not in meta


def _running_step_card(step_id: str, description: str) -> CognitionStepMessage:
    card = CognitionStepMessage(step_id, description, id=f"stp-retry-{step_id}")
    card._status = "running"
    return card


def test_step_card_retry_header_meta_running() -> None:
    card = _running_step_card("s1", "flaky step")
    card.set_retry(2, 5, prior_tool_calls=12, prior_duration_ms=27_000)
    content = card._step_header_content()
    assert "↻ retry 2/5" in content.plain


def test_step_card_retry_header_meta_recovered_terminal() -> None:
    card = _running_step_card("s2", "flaky step")
    card.set_retry(2, 5, prior_tool_calls=12, prior_duration_ms=27_000)
    card.set_complete(
        True,
        40_000,
        5,
        "done",
        retry_attempt=3,
        recovered=True,
        prior_tool_calls=12,
        prior_duration_ms=27_000,
    )
    content = card._step_header_content()
    assert "recovered · prior 12 tools" in content.plain


def test_step_card_retry_header_meta_exhausted_terminal() -> None:
    card = _running_step_card("s3", "flaky step")
    card.set_complete(
        False,
        40_000,
        3,
        "boom",
        retry_attempt=6,
        recovered=False,
        prior_tool_calls=18,
        prior_duration_ms=90_000,
    )
    content = card._step_header_content()
    assert "failed after 6 attempts" in content.plain


def _with_status_widget(card: CognitionStepMessage) -> CognitionStepMessage:
    """Attach mock status/detail widgets capturing update() payloads."""
    widget = MagicMock()
    widget.display = False
    card._status_widget = widget
    card._detail_widget = MagicMock()
    return card


def _last_update_text(card: CognitionStepMessage) -> str:
    assert card._status_widget is not None
    args, _ = card._status_widget.update.call_args
    return _plain(args[0])


def test_step_card_retry_footer_status_line() -> None:
    card = _with_status_widget(_running_step_card("s4", "flaky step"))
    card.set_retry(2, 5, prior_tool_calls=12, prior_duration_ms=27_000, next_backoff_ms=8000)
    text = _last_update_text(card)
    assert "↻ retry 2/5" in text
    assert "12 tools" in text
    assert "27s" in text


def test_step_card_recovered_completed_footer() -> None:
    card = _with_status_widget(_running_step_card("s5", "flaky step"))
    card.set_complete(
        True,
        40_000,
        5,
        "done",
        retry_attempt=3,
        recovered=True,
        prior_tool_calls=12,
        prior_duration_ms=27_000,
    )
    text = _last_update_text(card)
    assert "Completed" in text
    assert "recovered · prior 12 tools" in text


def test_normalize_todo_items() -> None:
    assert normalize_todo_items(
        [
            {"content": "Survey docs", "status": "in_progress"},
            {"text": "Fix errors", "status": "pending"},
            "plain item",
            {"content": "  "},
        ]
    ) == [
        {"content": "Survey docs", "status": "in_progress"},
        {"content": "Fix errors", "status": "pending"},
        {"content": "plain item", "status": "pending"},
    ]


def test_activity_tree_todo_above_tools() -> None:
    card = CognitionStepMessage("TD-01", "Scan Frontend and Backend", id="stp-todo")
    card._status = "running"
    card.set_todos(
        [
            {"content": "Survey frontend tree", "status": "in_progress"},
            {"content": "Survey backend tree", "status": "pending"},
        ]
    )
    card.add_tool_call(
        "TD_01:s:list_files:0",
        "list_files",
        {"path": "~/Workspace/Longan"},
    )
    text = _plain(card._step_task_activity_content())
    assert "TODO" in text
    assert "TOOL CALLS" in text
    assert "Survey frontend tree" in text
    assert "ListFiles" in text
    todo_idx = text.index("TODO")
    tools_idx = text.index("TOOL CALLS")
    assert todo_idx < tools_idx
    assert tools_idx < text.index("ListFiles")


def test_write_todos_json_string_args_populate_todo_section() -> None:
    """Streaming may deliver todos as a JSON string inside args."""
    import json

    card = CognitionStepMessage("TD-06", "Plan work", id="stp-wt-json")
    payload = [
        {"content": "A", "status": "pending"},
        {"content": "B", "status": "in_progress"},
    ]
    card.add_tool_call(
        "TD_06:s:write_todos:0",
        "WriteTodos",
        {"todos": json.dumps(payload)},
    )
    text = _plain(card._step_task_activity_content())
    assert "TODO" in text
    assert "A" in text and "B" in text


def test_write_todos_tool_args_populate_todo_section() -> None:
    """Todo list comes from write_todos wire args (daemon does not emit todos)."""
    card = CognitionStepMessage("TD-04", "Plan work", id="stp-wt-args")
    card.add_tool_call(
        "TD_04:s:write_todos:0",
        "write_todos",
        {
            "todos": [
                {"content": "Survey frontend tree", "status": "in_progress"},
                {"content": "Survey backend tree", "status": "pending"},
            ]
        },
    )
    card.add_tool_call("TD_04:s:grep:0", "grep", {"pattern": "x"})
    text = _plain(card._step_task_activity_content())
    assert "TODO" in text
    assert "Survey frontend tree" in text
    assert "Survey backend tree" in text
    assert "TOOL CALLS" in text
    assert "Grep" in text
    assert "write_todos" not in text.lower()


def test_write_todos_arg_updates_refresh_todo_section() -> None:
    card = CognitionStepMessage("TD-05", "Plan work", id="stp-wt-upd")
    card.add_tool_call("TD_05:s:write_todos:0", "write_todos", {"todos": []})
    assert card._todos == []
    card.update_tool_args(
        "TD_05:s:write_todos:0",
        {"todos": [{"content": "Ship it", "status": "completed"}]},
    )
    text = _plain(card._step_task_activity_content())
    assert "TODO" in text
    assert "Ship it" in text
    assert "writetodos" not in text.lower().replace(" ", "")


def test_write_todos_hidden_from_tools_when_todo_section_live() -> None:
    card = CognitionStepMessage("TD-02", "Plan work", id="stp-hide-wt")
    card.set_todos([{"content": "Do work", "status": "pending"}])
    card.add_tool_call(
        "TD_02:s:write_todos:0",
        "write_todos",
        {"todos": [{"content": "Do work", "status": "pending"}]},
    )
    card.add_tool_call("TD_02:s:grep:0", "grep", {"pattern": "x"})
    text = _plain(card._step_task_activity_content())
    assert "TODO" in text
    assert "Do work" in text
    assert "write_todos" not in text.lower()
    assert "Grep" in text


def test_title_preview_keeps_compact_meta_visible() -> None:
    long_desc = "Scan Frontend and Backend without truncating this brief"
    card = CognitionStepMessage("TD-03", long_desc, id="stp-title")
    card._status = "running"
    card._start_time = 0.0
    card.add_tool_call("TD_03:s:grep:0", "grep", {})
    card.add_tool_call(
        "TD_03:s:task:0",
        "task",
        {"subagent_type": "deep_research", "description": "scan"},
        is_task_row=True,
    )
    card.record_token_usage(1200, 340)
    mock_header = MagicMock()
    card._header_widget = mock_header
    with patch.object(theme, "get_theme_colors", return_value=_mock_theme_colors()):
        card._refresh_header_title()
    text = _plain(mock_header.update.call_args[0][0])
    assert "Scan Frontend and Backend" in text
    assert "…" in text
    assert long_desc not in text
    assert "1/1" in text
    assert "↑1.2K" in text
    assert "↓340" in text
