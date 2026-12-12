"""Tests for the aligned exit summary."""

from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest
from rich.console import Console

from soothe_cli.cli.commands import run_cmd

_LOOP_ID = "ses_d969dca88ffe651o8EPmrElrqj"


def _app_result() -> MagicMock:
    result = MagicMock()
    result.loop_id = _LOOP_ID
    return result


def _patch_summary(monkeypatch: pytest.MonkeyPatch, response: dict[str, object]) -> None:
    async def fake_rpc(*_args, **_kwargs):  # noqa: ARG001
        return response

    monkeypatch.setattr("soothe_cli.cli.execution.launcher.get_last_app_result", _app_result)
    monkeypatch.setattr("soothe_client.protocol1_rpc", fake_rpc)
    monkeypatch.setattr("soothe_client.websocket_url_from_config", lambda _cfg: "ws://test")


def test_exit_summary_prints_aligned_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Session topic and resume command are printed as aligned label/value rows."""
    _patch_summary(monkeypatch, {"loops": [{"loop_id": _LOOP_ID, "topic": "Quick check-in"}]})
    monkeypatch.setattr(run_cmd, "console", Console(stderr=True, force_terminal=False))

    run_cmd._echo_exit_summary(MagicMock())

    lines = capsys.readouterr().err.splitlines()
    assert lines == [
        "Session   Quick check-in",
        f"Continue  soothe loop resume {_LOOP_ID}",
    ]


def test_exit_summary_falls_back_to_prompt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing topic falls back to the loop's first prompt."""
    _patch_summary(monkeypatch, {"loops": [{"loop_id": _LOOP_ID, "prompt": "First goal"}]})
    monkeypatch.setattr(run_cmd, "console", Console(stderr=True, force_terminal=False))

    run_cmd._echo_exit_summary(MagicMock())

    assert "Session   First goal" in capsys.readouterr().err


def test_exit_summary_escapes_topic_markup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """User-derived topic text is printed literally, not parsed as Rich markup."""
    _patch_summary(monkeypatch, {"loops": [{"loop_id": _LOOP_ID, "topic": "Fix [bold]tag"}]})
    monkeypatch.setattr(run_cmd, "console", Console(stderr=True, force_terminal=False))

    run_cmd._echo_exit_summary(MagicMock())

    assert "Session   Fix [bold]tag" in capsys.readouterr().err


def test_exit_summary_defaults_when_topic_unavailable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An RPC failure still prints the aligned block with a default session label."""
    _patch_summary(monkeypatch, {"error": "daemon unreachable"})
    monkeypatch.setattr(run_cmd, "console", Console(stderr=True, force_terminal=False))

    run_cmd._echo_exit_summary(MagicMock())

    assert "Session   Untitled session" in capsys.readouterr().err


def test_exit_summary_skips_without_loop_id(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No summary when the TUI never attached to a loop."""
    monkeypatch.setattr("soothe_cli.cli.execution.launcher.get_last_app_result", lambda: None)

    run_cmd._echo_exit_summary(MagicMock())

    assert capsys.readouterr().err == ""


def _patch_run_impl(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = MagicMock()
    cfg.logging_level = None
    monkeypatch.setattr(run_cmd, "load_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "setup_logging", lambda *_a, **_k: None)
    monkeypatch.setattr(run_cmd, "run_headless", lambda *_a, **_k: None)
    monkeypatch.setattr(run_cmd, "run_tui", lambda *_a, **_k: None)
    monkeypatch.setattr(run_cmd, "_echo_exit_summary", lambda _cfg: None)
    monkeypatch.setattr(run_cmd, "console", Console(stderr=True, force_terminal=False))


def test_run_impl_prints_aligned_running_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Elapsed time is printed as an aligned dim-label/bold-value row."""
    _patch_run_impl(monkeypatch)

    run_cmd.run_impl(prompt="hello", resume_loop_id=None, no_tui=False)

    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1
    assert re.fullmatch(r"Running   \d+\.\d{2}s", lines[0])


def test_run_impl_prints_running_row_in_tui_mode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The aligned running row also appears for TUI runs."""
    _patch_run_impl(monkeypatch)

    run_cmd.run_impl(prompt=None, resume_loop_id=None, no_tui=False)

    assert re.fullmatch(r"Running   \d+\.\d{2}s", capsys.readouterr().err.strip())
