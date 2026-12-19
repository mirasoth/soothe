"""Tests for config file watching behavior."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from soothe.config.reload import ConfigWatcher


def _start_with_captured_handler(watcher: ConfigWatcher, watched_path: Path) -> object:
    """Start the observer with a fake backend and return its event handler."""
    watcher.watch_config(watched_path, "agent", loader=MagicMock(return_value={}))
    observer = MagicMock()
    with patch("watchdog.observers.Observer", return_value=observer):
        watcher._start_observer()
    assert observer.schedule.call_count == 1
    return observer.schedule.call_args.args[0]


def test_created_and_modified_forward_watched_paths(tmp_path: Path) -> None:
    """Creation and modification events both forward watched files."""
    path = tmp_path / "config.yml"
    watcher = ConfigWatcher()
    handler = _start_with_captured_handler(watcher, path)
    forwarded: list[Path] = []
    watcher._on_file_modified = MagicMock(side_effect=forwarded.append)

    event = SimpleNamespace(is_directory=False, src_path=str(path))
    handler.on_modified(event)  # type: ignore[attr-defined]
    handler.on_created(event)  # type: ignore[attr-defined]

    assert forwarded == [path, path]


def test_created_and_modified_ignore_directories_and_unwatched_paths(tmp_path: Path) -> None:
    """Neither handler reacts to directories or files outside the watch set."""
    path = tmp_path / "config.yml"
    watcher = ConfigWatcher()
    handler = _start_with_captured_handler(watcher, path)
    watcher._on_file_modified = MagicMock()

    for call in (handler.on_modified, handler.on_created):  # type: ignore[attr-defined]
        call(SimpleNamespace(is_directory=True, src_path=str(path)))
        call(SimpleNamespace(is_directory=False, src_path=str(tmp_path / "other.yml")))

    watcher._on_file_modified.assert_not_called()  # type: ignore[attr-defined]
