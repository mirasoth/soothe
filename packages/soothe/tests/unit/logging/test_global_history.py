"""Tests for JSONL global input history reads."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from soothe.logging.global_history import GlobalInputHistory


def _write_lines(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _history(path: Path) -> GlobalInputHistory:
    return GlobalInputHistory(history_file=str(path))


def test_reads_skip_blank_malformed_and_non_dict_lines(tmp_path: Path) -> None:
    """Both readers apply the same JSONL parse rules."""
    path = tmp_path / "history.jsonl"
    entries = [
        {"index": 0, "text": "first", "thread_id": "t1"},
        {"index": 1, "text": "", "thread_id": "t1"},
        {"index": 2, "text": "second", "thread_id": "t2", "metadata": {"k": "v"}},
    ]
    _write_lines(
        path,
        [
            "",
            "   ",
            "{broken json",
            '"bare string"',
            "42",
            *[json.dumps(entry) for entry in entries],
        ],
    )
    history = _history(path)

    assert history.get_recent() == ["first", "second"]
    assert history.get_entries() == entries
    assert history.get_recent(limit=1) == ["second"]
    assert history.get_entries(limit=1) == [entries[-1]]
    assert history.get_recent(limit=0) == ["first", "second"]
    assert history.get_entries(limit=0) == entries


def test_read_failure_returns_empty_and_logs_each_reader(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreadable file yields empty results with the reader-specific log."""
    path = tmp_path / "history.jsonl"
    _write_lines(path, [json.dumps({"index": 0, "text": "first", "thread_id": "t1"})])
    history = _history(path)

    with (
        caplog.at_level(logging.DEBUG, logger="soothe.logging.global_history"),
        patch.object(Path, "open", side_effect=OSError("boom")),
    ):
        assert history.get_recent() == []
        assert history.get_entries() == []

    assert "Failed to read global history for recent" in caplog.text
    assert "Failed to read global history entries" in caplog.text


def test_initial_load_logs_malformed_lines_and_continues_index(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The startup loader reports malformed lines and seeds the index counter."""
    path = tmp_path / "history.jsonl"
    _write_lines(
        path,
        [
            json.dumps({"index": 0, "text": "first", "thread_id": "t1"}),
            "{broken json",
            json.dumps({"index": 1, "text": "second", "thread_id": "t1"}),
        ],
    )

    with caplog.at_level(logging.DEBUG, logger="soothe.logging.global_history"):
        history = _history(path)

    assert "Skipping malformed history line" in caplog.text
    assert history._index_counter == 2
    assert [entry.get("text") for entry in history._recent_cache] == ["first", "second"]
