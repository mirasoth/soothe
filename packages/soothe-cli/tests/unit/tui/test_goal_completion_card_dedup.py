"""Structured goal-completion report-card dedup (IG-836)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from soothe_client.display.transcript_types import MessageData, MessageType

from soothe_cli.tui.app._messages_mixin import _MessagesMixin


class _FakeStore:
    def __init__(self) -> None:
        self._msgs: list[MessageData] = []

    def append(self, msg: MessageData) -> None:
        self._msgs.append(msg)

    def get_all_messages(self) -> list[MessageData]:
        return list(self._msgs)

    def update_message(self, card_id: str, **fields: Any) -> bool:
        return False


class _DedupHost(_MessagesMixin):
    """Minimal host exercising ``_assistant_card_already_visible``."""

    def __init__(self, adapter: SimpleNamespace | None = None) -> None:
        self._message_store = _FakeStore()
        self._ui_adapter = adapter or SimpleNamespace(
            _goal_completion_mounted_this_turn=False,
            _clarification_input_by_step={},
        )


def _report_card(content: str = "## Goal complete\n\nAll done.") -> MessageData:
    return MessageData(
        type=MessageType.ASSISTANT,
        content=content,
        id="asst-report",
        loop_output_phase="goal_completion",
    )


def _plan_review_widget(body_markdown: str) -> MagicMock:
    widget = MagicMock()
    widget._is_plan_review = True
    widget._body_markdown = body_markdown.strip()
    widget._submitted = False
    widget._origin_node = "plan_mode_review"
    return widget


def test_report_card_suppressed_when_stream_mounted_report() -> None:
    host = _DedupHost(
        adapter=SimpleNamespace(
            _goal_completion_mounted_this_turn=True,
            _clarification_input_by_step={},
        )
    )

    assert host._assistant_card_already_visible(_report_card()) is True


def test_report_card_mounts_without_flag_even_when_text_matches() -> None:
    """No content sniffing: a lookalike assistant body must not suppress a report."""
    host = _DedupHost()
    host._message_store.append(
        MessageData(
            type=MessageType.ASSISTANT, content="## Goal complete\n\nAll done.", id="asst-1"
        )
    )

    assert host._assistant_card_already_visible(_report_card()) is False


def test_report_card_mounts_without_flag_even_when_plan_review_overlaps() -> None:
    body = "## Goal complete\n\nAll done."
    host = _DedupHost(
        adapter=SimpleNamespace(
            _goal_completion_mounted_this_turn=False,
            _clarification_input_by_step={"plan_mode_review": _plan_review_widget(body)},
        )
    )

    assert host._assistant_card_already_visible(_report_card(body)) is False


def test_non_report_card_keeps_content_suppression() -> None:
    host = _DedupHost()
    host._message_store.append(
        MessageData(type=MessageType.ASSISTANT, content="Same body", id="asst-1")
    )
    card = MessageData(type=MessageType.ASSISTANT, content="Same body", id="asst-2")

    assert host._assistant_card_already_visible(card) is True


def test_non_report_card_keeps_plan_review_suppression() -> None:
    body = "## Plan\n\n1. First step.\n2. Second step."
    host = _DedupHost(
        adapter=SimpleNamespace(
            _goal_completion_mounted_this_turn=False,
            _clarification_input_by_step={"plan_mode_review": _plan_review_widget(body)},
        )
    )
    card = MessageData(type=MessageType.ASSISTANT, content=body, id="asst-1")

    assert host._assistant_card_already_visible(card) is True


def test_flag_still_suppresses_non_report_cards() -> None:
    host = _DedupHost(
        adapter=SimpleNamespace(
            _goal_completion_mounted_this_turn=True,
            _clarification_input_by_step={},
        )
    )
    card = MessageData(type=MessageType.ASSISTANT, content="unrelated", id="asst-1")

    assert host._assistant_card_already_visible(card) is True
