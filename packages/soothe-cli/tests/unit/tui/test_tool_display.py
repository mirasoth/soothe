"""Unit tests for step-card tool activity line formatting."""

from __future__ import annotations

from soothe_client.wire.protocol import preview_first

from soothe_cli.display.tool_display import (
    abbreviate_tool_error_message,
    display_width,
    format_step_tool_activity_command,
    format_step_tool_activity_line,
    format_step_tool_activity_status_tail,
    wrap_to_width,
)


def test_wrap_to_width_short_text_single_chunk() -> None:
    """Text within the budget returns as one unchanged chunk."""
    assert wrap_to_width("hello", 10) == ["hello"]


def test_wrap_to_width_splits_long_text() -> None:
    """A line wider than the budget splits into width-bounded chunks."""
    text = "x" * 25
    chunks = wrap_to_width(text, 10)
    assert "".join(chunks) == text
    assert all(display_width(c) <= 10 for c in chunks)
    assert len(chunks) == 3


def test_wrap_to_width_never_splits_wide_chars() -> None:
    """East-Asian wide chars (2 columns) are never split mid-cell."""
    text = "你" * 7  # 14 columns
    chunks = wrap_to_width(text, 5)
    assert "".join(chunks) == text
    assert all(display_width(c) <= 5 for c in chunks)
    assert all(set(c) <= {"你"} for c in chunks)


def test_wrap_to_width_non_positive_budget_returns_whole() -> None:
    """Non-positive budget returns the text unchanged (caller handles bound)."""
    assert wrap_to_width("abc", 0) == ["abc"]
    assert wrap_to_width("abc", -1) == ["abc"]


def test_format_command_shows_all_present_args() -> None:
    line = format_step_tool_activity_command("grep", {"pattern": "foo", "path": "/tmp"})
    assert line.startswith("Grep(foo")
    assert "path=" in line


def test_format_command_includes_read_file_offset() -> None:
    line = format_step_tool_activity_command(
        "read_file",
        {
            "file_path": "/Users/tester/project/README.md",
            "offset": 100,
        },
    )
    assert line.startswith("ReadFile(")
    assert "offset=100" in line


def test_format_command_abbreviates_path_arg() -> None:
    line = format_step_tool_activity_command(
        "read_file",
        {"file_path": "/Users/tester/project/src/main.py"},
    )
    assert line.startswith("ReadFile(")
    assert "~/" in line or "main.py" in line
    assert "offset=" not in line


def test_format_command_without_args_is_display_name_only() -> None:
    assert format_step_tool_activity_command("grep", {}) == "Grep"


def test_format_command_parses_raw_args_payload() -> None:
    line = format_step_tool_activity_command(
        "list_files",
        {"_raw": '{"path":"/Users/tester/project"}'},
    )
    assert line.startswith("ListFiles(")
    assert "project" in line


def test_format_command_parses_json_string_value_payload() -> None:
    line = format_step_tool_activity_command(
        "glob",
        {"value": '{"glob_pattern":"**/*.py"}'},
    )
    assert line == "Glob(**/*.py)"


def test_format_status_tail_success_duration() -> None:
    assert format_step_tool_activity_status_tail("success", duration_ms=3200) == " (3.2s)"


def test_format_status_tail_error_with_message() -> None:
    tail = format_step_tool_activity_status_tail(
        "error",
        error="Tavily API key is missing or invalid",
    )
    assert tail == " · Tavily API key is missing or invalid"


def test_format_status_tail_error_generic_falls_back_to_failed() -> None:
    assert format_step_tool_activity_status_tail("error", error="failed") == " · failed"
    assert format_step_tool_activity_status_tail("error", error="") == " · failed"


def test_abbreviate_tool_error_message_json_envelope() -> None:
    msg = abbreviate_tool_error_message('{"success": false, "error": "HTTP 429 Too Many Requests"}')
    assert msg == "HTTP 429 Too Many Requests"


def test_abbreviate_tool_error_message_strips_error_prefix() -> None:
    msg = abbreviate_tool_error_message("Error: connection refused by peer")
    assert msg == "connection refused by peer"


def test_abbreviate_tool_error_message_multiline_first_line() -> None:
    msg = abbreviate_tool_error_message("Rate limit exceeded\nRetry after 60s")
    assert msg == "Rate limit exceeded"


def test_format_activity_line_combines_command_and_tail() -> None:
    line = format_step_tool_activity_line(
        "glob",
        {"pattern": "**/*.py"},
        "running",
    )
    assert line == "Glob(**/*.py) · running"


def test_format_command_edit_file_multiline_args_single_line() -> None:
    """edit_file old_string/new_string previews must not break activity rows."""
    old_string = "### Design Specifications\n| RFC | Title |\n|---|---|"
    new_string = "### Design Specifications\n| RFC | Title |\n|---|---|\n| [RFC-000](specs/RFC-000)"
    line = format_step_tool_activity_command(
        "edit_file",
        {
            "file_path": "/Users/tester/project/docs/user_guide.md",
            "old_string": old_string,
            "new_string": new_string,
        },
    )
    compact_old = " ".join(old_string.split())
    compact_new = " ".join(new_string.split())
    assert "\n" not in line
    assert line.startswith("EditFile(")
    assert f"new_string={preview_first(compact_new, 30)}" in line
    assert f"old_string={preview_first(compact_old, 30)}" in line
