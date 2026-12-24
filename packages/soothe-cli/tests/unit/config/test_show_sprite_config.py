"""Tests for the TUI sprite visibility knob and its env override."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from soothe_cli._env_vars import SHOW_SPRITE, env_flag_enabled, env_flag_override
from soothe_cli.cli.main import app
from soothe_cli.config.loader import load_config, reset_runtime_config


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SHOW_SPRITE, raising=False)
    reset_runtime_config()
    yield
    reset_runtime_config()


@pytest.mark.parametrize("value", ("1", "true", "YES", "on"))
def test_env_flag_override_truthy(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(SHOW_SPRITE, value)
    assert env_flag_override(SHOW_SPRITE) is True
    assert env_flag_enabled(SHOW_SPRITE) is True


@pytest.mark.parametrize("value", ("0", "false", "NO", "off"))
def test_env_flag_override_falsy(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(SHOW_SPRITE, value)
    assert env_flag_override(SHOW_SPRITE) is False
    assert env_flag_enabled(SHOW_SPRITE) is False


@pytest.mark.parametrize("value", ("", "maybe", "2"))
def test_env_flag_override_unrecognized(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(SHOW_SPRITE, value)
    assert env_flag_override(SHOW_SPRITE) is None
    assert env_flag_enabled(SHOW_SPRITE) is False


def test_env_flag_override_unset() -> None:
    assert env_flag_override(SHOW_SPRITE) is None


def test_sprite_defaults_to_shown() -> None:
    result = CliRunner().invoke(app, ["help"])
    assert result.exit_code == 0
    assert load_config().show_sprite is True


@pytest.mark.parametrize(
    ("value", "expected"),
    (("0", False), ("false", False), ("1", True), ("maybe", True)),
)
def test_sprite_env_override(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    monkeypatch.setenv(SHOW_SPRITE, value)
    result = CliRunner().invoke(app, ["help"])
    assert result.exit_code == 0
    assert load_config().show_sprite is expected


def test_no_sprite_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SHOW_SPRITE, "1")
    result = CliRunner().invoke(app, ["--no-sprite", "help"])
    assert result.exit_code == 0
    assert load_config().show_sprite is False


def test_sprite_flag_wins_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SHOW_SPRITE, "0")
    result = CliRunner().invoke(app, ["--sprite", "help"])
    assert result.exit_code == 0
    assert load_config().show_sprite is True
