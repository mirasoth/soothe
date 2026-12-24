"""Regression tests for completion-space index → text-area index mapping.

Command mode strips the ``/`` prefix from the text area, so completion-space
positions inside the prefix legitimately map to the text-area start. The
mapping used to warn on every such position (``index 0 mapped to -1``), which
flooded the CLI log on each command completion.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from soothe_cli.tui.widgets.chat_input import ChatInput

_LOGGER = "soothe_cli.tui.widgets.chat_input"


@pytest.fixture
def chat_input() -> ChatInput:
    widget = ChatInput()
    text_area = MagicMock()
    text_area.text = ""
    widget._text_area = text_area
    widget.mode = "command"
    widget._completion_prefix_len = 1
    return widget


def test_index_inside_stripped_prefix_maps_to_start_without_warning(
    chat_input: ChatInput, caplog: pytest.LogCaptureFixture
) -> None:
    chat_input._text_area.text = "run foo"

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        assert chat_input._completion_index_to_text_index(0) == 0

    assert not [r for r in caplog.records if "outside [" in r.getMessage()]


def test_index_past_end_still_warns_and_clamps(
    chat_input: ChatInput, caplog: pytest.LogCaptureFixture
) -> None:
    chat_input._text_area.text = "run foo"

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        assert chat_input._completion_index_to_text_index(99) == len("run foo")

    assert [r for r in caplog.records if "outside [" in r.getMessage()]
