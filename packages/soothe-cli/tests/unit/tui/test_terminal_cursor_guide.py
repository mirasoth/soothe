"""Tests for iTerm2 cursor-guide handling in the Textual TUI."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from soothe_cli.tui.app import _terminal
from soothe_cli.tui.app._messages_mixin import _MessagesMixin


def test_init_disables_guide_without_restore_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """Launch disables the guide but does not arrange to re-enable it."""
    writes: list[str] = []
    registrations: list[object] = []
    monkeypatch.setattr(_terminal, "_write_iterm_escape", writes.append)
    monkeypatch.setattr("atexit.register", registrations.append)

    _terminal.init_terminal_integration()

    assert writes == [_terminal._ITERM_CURSOR_GUIDE_OFF]
    assert registrations == []
    assert not hasattr(_terminal, "_ITERM_CURSOR_GUIDE_ON")
    assert not hasattr(_terminal, "_restore_cursor_guide")


def test_exit_does_not_reenable_guide(monkeypatch: pytest.MonkeyPatch) -> None:
    """Quitting the app writes no iTerm2 escape sequence."""
    written: list[str] = []

    class _Stderr:
        def write(self, text: str) -> None:
            written.append(text)

        def flush(self) -> None:
            pass

    class _AppStub(_MessagesMixin):
        def __init__(self) -> None:
            self._prepare_shutdown = MagicMock()

    exits: list[dict[str, object]] = []
    monkeypatch.setattr("textual.app.App.exit", lambda *_args, **kwargs: exits.append(kwargs))
    monkeypatch.setattr(_terminal, "_IS_ITERM", True)
    monkeypatch.setattr("sys.__stderr__", _Stderr())

    _AppStub().exit()

    assert written == []
    assert len(exits) == 1
