"""Regression tests for stale clarification release on goal terminal (loop 4e55).

A clarification/tool-approval card left unsubmitted by a goal that later
terminated (answered as a new goal, cancelled, or consumed server-side)
keeps ``_has_active_qa_widget()`` True, which latches
``_queue_drain_blocked()`` — locally queued goals then stay in the
"submitted" state forever even though the loop is idle. The fix releases
the orphaned QA state when the loop's terminal boundary (STRANGE_LOOP_COMPLETED)
arrives.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe_cli.tui.app._messages_mixin import _MessagesMixin
from soothe_cli.tui.textual_adapter import _release_stale_clarification_state
from soothe_cli.tui.widgets.messages.structured_ask_user import StructuredAskUserWidget


def _make_widget(origin_node: str = "", *, submitted: bool = False) -> MagicMock:
    widget = MagicMock(spec=StructuredAskUserWidget)
    widget._submitted = submitted
    widget._origin_node = origin_node
    widget.void_stale = MagicMock()
    return widget


class _DrainHost(_MessagesMixin):
    """Minimal host exercising ``_has_active_qa_widget``."""

    def __init__(self, adapter: object) -> None:
        self._ui_adapter = adapter


# ---------------------------------------------------------------------------
# _release_stale_clarification_state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_release_voids_stale_widgets_and_clears_flag() -> None:
    stale = _make_widget(origin_node="plan_mode_review")
    submitted = _make_widget(submitted=True)
    adapter = MagicMock()
    adapter._clarification_pending = True
    adapter._clarification_answers_pending = ["全部移除"]
    adapter._clarification_input_by_step = {
        "plan_mode_review": stale,
        "answered-step": submitted,
    }
    dock = MagicMock()
    dock.pop_card = AsyncMock()
    adapter._approval_dock = dock

    changed = await _release_stale_clarification_state(adapter)

    assert changed is True
    assert adapter._clarification_pending is False
    assert adapter._clarification_answers_pending is None
    # Stale card voided and evicted; submitted card untouched.
    stale.void_stale.assert_called_once()
    dock.pop_card.assert_awaited_once_with(stale)
    assert adapter._clarification_input_by_step == {"answered-step": submitted}


@pytest.mark.asyncio
async def test_release_keeps_registry_when_no_stale_widgets() -> None:
    submitted = _make_widget(submitted=True)
    adapter = MagicMock()
    adapter._clarification_pending = False
    adapter._clarification_answers_pending = None
    adapter._clarification_input_by_step = {"answered-step": submitted}
    adapter._approval_dock = None

    changed = await _release_stale_clarification_state(adapter)

    assert changed is False
    submitted.void_stale.assert_not_called()
    assert adapter._clarification_input_by_step == {"answered-step": submitted}


@pytest.mark.asyncio
async def test_release_clears_flag_even_without_widgets() -> None:
    """A deferred clarification leaves the flag latched with no card mounted."""
    adapter = MagicMock()
    adapter._clarification_pending = True
    adapter._clarification_answers_pending = None
    adapter._clarification_input_by_step = {}
    adapter._approval_dock = None

    changed = await _release_stale_clarification_state(adapter)

    assert changed is True
    assert adapter._clarification_pending is False


@pytest.mark.asyncio
async def test_release_without_dock_still_voids_widgets() -> None:
    widget = _make_widget(origin_node="tool_approval")
    adapter = MagicMock()
    adapter._clarification_pending = False
    adapter._clarification_answers_pending = None
    adapter._clarification_input_by_step = {"tool_approval": widget}
    adapter._approval_dock = None

    changed = await _release_stale_clarification_state(adapter)

    assert changed is True
    widget.void_stale.assert_called_once()
    assert adapter._clarification_input_by_step == {}


# ---------------------------------------------------------------------------
# Drain gate opens after release
# ---------------------------------------------------------------------------


def test_drain_gate_blocked_by_stale_widget_then_open_after_release() -> None:
    widget = _make_widget(origin_node="plan_mode_review")
    adapter = MagicMock()
    adapter._clarification_pending = True
    adapter._clarification_input_by_step = {"plan_mode_review": widget}
    host = _DrainHost(adapter)

    assert host._has_active_qa_widget() is True

    widget.void_stale.side_effect = lambda: setattr(widget, "_submitted", True)
    asyncio.run(_release_stale_clarification_state(adapter))

    assert host._has_active_qa_widget() is False
    assert host._ui_adapter._clarification_pending is False


# ---------------------------------------------------------------------------
# StructuredAskUserWidget.void_stale
# ---------------------------------------------------------------------------


def test_void_stale_marks_submitted_without_posting_message() -> None:
    widget = StructuredAskUserWidget(
        step_id="step-1",
        questions=[{"question": "Approve?", "header": "Plan review", "options": []}],
        origin_node="plan_mode_review",
    )
    posted: list[object] = []
    widget.post_message = lambda msg: posted.append(msg) or True  # type: ignore[method-assign]

    widget.void_stale()

    assert widget._submitted is True
    assert widget._voided is True
    assert widget._answers == []
    assert posted == []  # No Submitted event — must not route an empty answer.
    assert "is-submitted" in widget.classes


def test_void_stale_is_idempotent() -> None:
    widget = StructuredAskUserWidget(
        step_id="step-1",
        questions=["Q1"],
        origin_node="tool_approval",
    )
    widget._submitted = True
    widget._answers = ["Approve"]

    widget.void_stale()

    # An already-answered card is not clobbered by the stale release.
    assert widget._submitted is True
    assert widget._answers == ["Approve"]
    assert widget._voided is False
