"""Step card renders the tool-budget-exhausted badge and hides truncated prose.

A step cut short by the per-step tool call budget completes with
`reason="tool_budget_exhausted"`. The card must show the dedicated badge in
the footer/header instead of presenting the buffered (truncated) execute
prose as the step's result.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from textual.app import App, ComposeResult

from soothe_cli.tui.widgets.messages import CognitionStepMessage


class _StepCardApp(App[None]):
    """Minimal app that mounts a single step card."""

    def __init__(self, card: CognitionStepMessage) -> None:
        super().__init__()
        self.card = card

    def compose(self) -> ComposeResult:
        yield self.card


def _footer_plain(card: CognitionStepMessage) -> str:
    content = card._status_widget.update.call_args.args[0]  # noqa: SLF001
    return content.plain


@pytest.mark.asyncio
async def test_budget_exhausted_badge_renders_in_footer() -> None:
    card = CognitionStepMessage(
        "S-BUD-01",
        "Lookup sweep",
        interaction_mode=None,
        id="step-budget-badge",
    )
    async with _StepCardApp(card).run_test() as pilot:
        card._status_widget = MagicMock()
        card._detail_widget = MagicMock()
        card.set_running()
        card.append_execute_assistant_delta("Partial narration before the cut...")
        card.set_complete(True, 900, 75, "Done [75 tools]", reason="tool_budget_exhausted")
        await pilot.pause()

        assert "tool budget exhausted" in _footer_plain(card)


@pytest.mark.asyncio
async def test_budget_exhausted_badge_in_header_meta() -> None:
    card = CognitionStepMessage(
        "S-BUD-02",
        "Lookup sweep",
        interaction_mode=None,
        id="step-budget-header",
    )
    async with _StepCardApp(card).run_test() as pilot:
        card.set_running()
        card.set_complete(True, 900, 75, "Done [75 tools]", reason="tool_budget_exhausted")
        await pilot.pause()

        header = card._step_header_content()
        assert "tool budget exhausted" in header.plain


def _detail_text(content: object) -> str:
    """Extract source text from a detail update (renderer or plain str)."""
    md = getattr(content, "_markdown", None)
    if md is not None:
        return str(getattr(md, "markup", "") or "")
    return str(content)


@pytest.mark.asyncio
async def test_budget_exhausted_suppresses_truncated_prose() -> None:
    card = CognitionStepMessage(
        "S-BUD-03",
        "Lookup sweep",
        interaction_mode=None,
        id="step-budget-prose",
    )
    async with _StepCardApp(card).run_test() as pilot:
        card._status_widget = MagicMock()
        card._detail_widget = MagicMock()
        card.set_running()
        card.append_execute_assistant_delta("Truncated mid-hop narration that must not show.")
        card.set_complete(True, 900, 75, "Done [75 tools]", reason="tool_budget_exhausted")
        await pilot.pause()

        detail_content = card._detail_widget.update.call_args.args[0]
        assert "Truncated mid-hop narration" not in _detail_text(detail_content)


@pytest.mark.asyncio
async def test_plain_completion_keeps_prose_and_no_badge() -> None:
    card = CognitionStepMessage(
        "S-BUD-04",
        "Plain step",
        interaction_mode=None,
        id="step-budget-plain",
    )
    async with _StepCardApp(card).run_test() as pilot:
        card._status_widget = MagicMock()
        card._detail_widget = MagicMock()
        card.set_running()
        card.append_execute_assistant_delta("Full conclusion text for the step.")
        card.set_complete(True, 300, 2, "Done [2 tools]")
        await pilot.pause()

        assert "tool budget exhausted" not in _footer_plain(card)
        detail_content = card._detail_widget.update.call_args.args[0]
        assert "Full conclusion text" in _detail_text(detail_content)


def test_reason_roundtrip_via_deferred_complete() -> None:
    """Deferred replay (pre-mount completion) preserves the reason code."""
    card = CognitionStepMessage(
        "S-BUD-05",
        "Lookup sweep",
        interaction_mode=None,
        id="step-budget-deferred",
    )
    card.set_complete(True, 900, 75, "Done [75 tools]", reason="tool_budget_exhausted")
    assert card._deferred_complete is not None
    assert card._deferred_complete.reason == "tool_budget_exhausted"
    assert card._tool_budget_exhausted is True
