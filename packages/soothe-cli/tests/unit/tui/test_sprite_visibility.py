"""Tests that the CLI/env sprite knob gates the thinking-row duet."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe_cli.config.cli_config import CLIConfig
from soothe_cli.tui.app._app import SootheApp
from soothe_cli.tui.app._ui import _UIMixin


def _app_with_sprite(show_sprite: bool) -> _UIMixin:
    app = object.__new__(_UIMixin)
    app._show_sprite = show_sprite
    app._agent_running = True
    app._loading_widget = None
    app._ui_adapter = None
    app._tip_row = MagicMock()
    app._tip_row.take_slime_state.return_value = None
    app._inflight_turn_start = 1.0
    app._connect_spinner_start_mono = None
    app._hide_tip_row = MagicMock()
    app._refresh_token_displays = MagicMock()
    app.query_one = MagicMock(return_value=MagicMock(mount=AsyncMock()))
    return app


def test_soothe_app_reads_sprite_preference() -> None:
    assert SootheApp(daemon_config=CLIConfig(show_sprite=False))._show_sprite is False
    assert SootheApp(daemon_config=CLIConfig())._show_sprite is True


@pytest.mark.asyncio
async def test_sprite_disabled_creates_widget_without_duet() -> None:
    app = _app_with_sprite(False)
    await app._set_spinner("Thinking")

    widget = app._loading_widget
    assert widget is not None
    assert widget._animate_slime is False
    assert widget.dormant_duet_state() is None

    await app._set_spinner("Reading files")
    assert app._loading_widget is widget
    assert widget._animate_slime is False


@pytest.mark.asyncio
async def test_sprite_enabled_creates_widget_with_duet() -> None:
    app = _app_with_sprite(True)
    await app._set_spinner("Thinking")

    widget = app._loading_widget
    assert widget is not None
    assert widget._animate_slime is True
