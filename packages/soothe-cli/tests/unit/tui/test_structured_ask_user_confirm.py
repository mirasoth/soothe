"""IG-816: the veritas confirm window on ``StructuredAskUserWidget``."""

from __future__ import annotations

from typing import Any

import pytest
from textual.app import App, ComposeResult

from soothe_cli.tui.textual_adapter import (
    _auto_answer_of,
    _confirm_timeout_of,
    _should_show_clarification_prompt,
)
from soothe_cli.tui.widgets.messages.structured_ask_user import StructuredAskUserWidget

from .test_structured_ask_user import _question_dict


class _Harness(App[None]):
    def __init__(self, widget: StructuredAskUserWidget) -> None:
        super().__init__()
        self._widget = widget
        self.submitted: list[StructuredAskUserWidget.Submitted] = []
        self.expired = 0

    def compose(self) -> ComposeResult:
        yield self._widget

    def on_structured_ask_user_widget_auto_confirm_expired(
        self, event: StructuredAskUserWidget.AutoConfirmExpired
    ) -> None:
        event.stop()
        self.expired += 1
        event.widget._finalize()

    def on_structured_ask_user_widget_submitted(
        self, event: StructuredAskUserWidget.Submitted
    ) -> None:
        event.stop()
        self.submitted.append(event)


def _widget(**kwargs: Any) -> StructuredAskUserWidget:
    defaults: dict[str, Any] = {
        "auto_answer": ["API key"],
        "auto_confidence": 0.8,
        "confirm_timeout_s": 10.0,
    }
    defaults.update(kwargs)
    return StructuredAskUserWidget(
        step_id="step-1",
        questions=[_question_dict()],
        widget_id="w",
        id="w",
        **defaults,
    )


def _title(widget: StructuredAskUserWidget) -> str:
    plain = str(widget._title_content().plain)
    return plain.removeprefix("● ").strip()


@pytest.mark.asyncio
async def test_mount_preselects_the_proposal_and_counts_down() -> None:
    widget = _widget()
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert widget._selected == {0: 1}  # "API key"
        assert widget._highlighted == 1
        assert widget._confirm_timer is not None
        assert _title(widget) == "Veritas proposed an answer"
        line = str(widget.query_one("#saq-confirm-line").render())
        assert "Veritas proposes (0.80)" in line
        assert "applying in" in line


@pytest.mark.asyncio
async def test_expiry_finalizes_with_the_untouched_proposal() -> None:
    widget = _widget()
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        widget._confirm_remaining = 1
        widget._tick_confirm()
        await pilot.pause()
        assert app.expired == 1
        assert widget._confirm_timer is None
        assert len(app.submitted) == 1
        assert app.submitted[0].answers == ["API key"]
        assert app.submitted[0].source == "veritas"
        assert _title(widget) == "Answered (veritas, confirmed)"


@pytest.mark.asyncio
async def test_enter_on_the_proposal_confirms_it_early() -> None:
    widget = _widget()
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        widget.action_confirm()
        await pilot.pause()
        assert app.submitted[0].answers == ["API key"]
        assert app.submitted[0].source == "veritas"
        assert not widget._submit_review_open  # no recap for an untouched proposal


@pytest.mark.asyncio
async def test_navigation_takes_over_and_stops_the_timer() -> None:
    widget = _widget()
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        widget.action_next_option()
        await pilot.pause()
        assert widget._confirm_taken_over is True
        assert widget._confirm_timer is None
        assert _title(widget) == "Your decision (you took over)"
        assert "took over" in str(widget.query_one("#saq-confirm-line").render())
        # The countdown never fires afterwards.
        widget._tick_confirm()
        await pilot.pause()
        assert app.expired == 0


@pytest.mark.asyncio
async def test_picking_another_option_is_a_human_answer() -> None:
    widget = _widget()
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        widget._highlighted = 2  # "Session"
        widget.action_confirm()
        await pilot.pause()
        assert widget._confirm_taken_over is True
        assert widget._submit_review_open  # normal two-phase submit resumes
        widget._finalize()
        await pilot.pause()
        assert app.submitted[0].answers == ["Session"]
        assert app.submitted[0].source == "human"
        assert _title(widget) == "Answered (from human)"


@pytest.mark.asyncio
async def test_unknown_proposal_lands_in_the_custom_row() -> None:
    widget = _widget(auto_answer=["something else"])
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert widget._selected == {0: 3}
        assert widget._answers_collected() == ["something else"]


@pytest.mark.asyncio
async def test_external_answer_collapses_the_card_without_posting() -> None:
    widget = _widget()
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        widget.mark_answered_externally(["OAuth"], source="veritas")
        await pilot.pause()
        assert widget._submitted is True
        assert widget._confirm_timer is None
        assert app.submitted == []
        assert _title(widget) == "Answered (veritas, confirmed)"


@pytest.mark.asyncio
async def test_rearm_after_a_busy_turn_keeps_the_proposal() -> None:
    widget = _widget()
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        widget._stop_confirm_timer()
        widget.rearm_confirm_timer(1.0)
        await pilot.pause()
        assert widget._confirm_timer is not None
        assert widget._confirm_remaining == 1


def test_prompt_visibility_and_event_parsing() -> None:
    event = {
        "mode": "auto_confirm",
        "auto_answer": ["yes"],
        "confidence": 0.8,
        "confirm_timeout_s": 10,
    }
    assert _should_show_clarification_prompt(event_data=event, fallback_mode="auto") is True
    assert _auto_answer_of(event) == ["yes"]
    assert _confirm_timeout_of(event) == 10.0
    assert (
        _should_show_clarification_prompt(event_data={"mode": "auto"}, fallback_mode=None) is False
    )
    assert _auto_answer_of({"mode": "manual", "auto_answer": ["yes"]}) is None
    assert _auto_answer_of({"mode": "auto_confirm", "auto_answer": ["  "]}) is None


_APPROVAL_QUESTION = {
    "question": "Approve run_command (pytest -xvs)?",
    "header": "Approve run_command (pytest -xvs)",
    "options": [
        {"label": "Approve", "description": ""},
        {"label": "Reject", "description": ""},
        {"label": "Approve & remember", "description": ""},
    ],
}


def _approval_widget(answer: str) -> StructuredAskUserWidget:
    return StructuredAskUserWidget(
        step_id="step-1",
        questions=[_APPROVAL_QUESTION],
        origin_node="tool_approval",
        widget_id="w",
        id="w",
        allow_custom=False,
        auto_answer=[answer],
        auto_confidence=0.9,
        confirm_timeout_s=10.0,
    )


@pytest.mark.asyncio
async def test_tool_approval_card_proposes_the_veritas_decision() -> None:
    widget = _approval_widget("Approve")
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert widget._selected == {0: 0}
        assert widget._confirm_timer is not None
        assert "veritas proposes: Approve" in _title(widget)
        widget.action_confirm()  # Enter on the proposal = confirm
        await pilot.pause()
        assert app.submitted[0].answers[:1] == ["Approve"]
        assert app.submitted[0].source == "veritas"


@pytest.mark.asyncio
async def test_tool_approval_expiry_applies_the_proposal() -> None:
    widget = _approval_widget("Reject")
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        widget._confirm_remaining = 1
        widget._tick_confirm()
        await pilot.pause()
        assert app.submitted[0].answers[:1] == ["Reject"]
        assert app.submitted[0].source == "veritas"


@pytest.mark.asyncio
async def test_tool_approval_rejecting_the_proposal_is_a_human_decision() -> None:
    widget = _approval_widget("Approve")
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        widget.action_next_option()  # move to Reject: take-over
        widget.action_confirm()
        await pilot.pause()
        assert widget._confirm_taken_over is True
        assert app.submitted[0].answers[:1] == ["Reject"]
        assert app.submitted[0].source == "human"


@pytest.mark.asyncio
async def test_tool_approval_unmapped_proposal_becomes_a_human_gate() -> None:
    widget = _approval_widget("not-an-option")
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert widget._selected == {}
        widget._confirm_remaining = 1
        widget._tick_confirm()
        await pilot.pause()
        assert app.submitted == []  # never submits a partial approval
        assert widget._confirm_taken_over is True


@pytest.mark.asyncio
async def test_submitted_approval_card_has_no_extra_blank_lines() -> None:
    """Submitted cards match the RFC-501 one-blank-line inter-card rhythm."""
    widget = _approval_widget("Approve")
    app = _Harness(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert widget.query_one("#saq-confirm-line").display is True
        assert widget.query_one(".saq-answered-box").display is False
        widget.action_confirm()
        await pilot.pause()
        assert widget._submitted is True
        assert widget.query_one("#saq-confirm-line").display is False
        assert widget.query_one(".saq-answered-box").display is True
        assert widget.styles.margin.bottom == 1
        assert widget.query_one(".saq-answered-box").styles.margin.bottom == 0
