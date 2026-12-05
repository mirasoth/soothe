"""CognitionReasonMessage collapsible last-agent-message branch."""

from __future__ import annotations

import pytest
from textual.app import App, ComposeResult

from soothe_cli.settings import get_glyphs
from soothe_cli.tui.widgets.messages import CognitionReasonMessage


class _ReasonCardHarnessApp(App[None]):
    """Minimal app that mounts a single cognition reason card."""

    def __init__(self, **card_kwargs: object) -> None:
        super().__init__()
        self.card = CognitionReasonMessage(id="reason-card", **card_kwargs)  # type: ignore[arg-type]

    def compose(self) -> ComposeResult:
        yield self.card


_REPORT_KWARGS = {
    "status": "",
    "iteration": 2,
    "plan_action": "",
    "assessment_reasoning": "",
    "plan_reasoning": "I finished the first step.",
    "last_agent_message": "The grep found 3 matches in binding.py.",
}


@pytest.mark.asyncio
async def test_branch_hidden_when_no_last_agent_message() -> None:
    """Cards without a last agent message show no branch and never toggle."""
    async with _ReasonCardHarnessApp(
        status="continue",
        iteration=1,
        plan_action="new",
        assessment_reasoning="Progress looks good.",
        plan_reasoning="",
    ).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()
        assert card._branch_collapsible() is False
        assert card._branch_widget is not None
        assert card._branch_widget.display is False
        assert card._chevron_widget is not None
        assert card._chevron_widget.display is False


@pytest.mark.asyncio
async def test_branch_collapsed_by_default() -> None:
    """The branch renders but stays hidden until the user expands it."""
    async with _ReasonCardHarnessApp(**_REPORT_KWARGS).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()
        assert card._branch_collapsible() is True
        assert card._branch_expanded is False
        assert card._branch_widget is not None
        assert card._branch_widget.display is False


@pytest.mark.asyncio
async def test_click_title_toggles_expand_then_collapse() -> None:
    """Clicking the card title expands the branch; clicking again collapses it."""
    async with _ReasonCardHarnessApp(**_REPORT_KWARGS).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()

        # Click on the card title — expands the branch.
        await pilot.click("#cognition-plan-header")
        await pilot.pause()
        assert card._branch_expanded is True
        assert card._branch_widget is not None
        assert card._branch_widget.display is True

        # Click the title again — collapses.
        await pilot.click("#cognition-plan-header")
        await pilot.pause()
        assert card._branch_expanded is False
        assert card._branch_widget is not None
        assert card._branch_widget.display is False


@pytest.mark.asyncio
async def test_click_on_branch_body_does_not_toggle() -> None:
    """Clicks on the expanded branch body never toggle the state."""
    async with _ReasonCardHarnessApp(**_REPORT_KWARGS).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()

        await pilot.click("#cognition-plan-header")
        await pilot.pause()
        assert card._branch_expanded is True

        # Click on the branch body itself — state unchanged.
        await pilot.click("#cognition-plan-branch")
        await pilot.pause()
        assert card._branch_expanded is True


@pytest.mark.asyncio
async def test_chevron_reflects_state() -> None:
    """The title-row chevron shows `▶` collapsed and `▼` expanded."""
    g = get_glyphs()
    async with _ReasonCardHarnessApp(**_REPORT_KWARGS).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()
        assert card._branch_chevron() == g.expand

        await pilot.click("#cognition-plan-header")
        await pilot.pause()
        assert card._branch_chevron() == g.collapse

        await pilot.click("#cognition-plan-header")
        await pilot.pause()
        assert card._branch_chevron() == g.expand


@pytest.mark.asyncio
async def test_no_chevron_without_branch() -> None:
    """Cards without a last agent message render no chevron marker."""
    async with _ReasonCardHarnessApp(
        status="",
        iteration=1,
        plan_action="",
        assessment_reasoning="Evidence is accumulating.",
        plan_reasoning="",
    ).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()
        assert card._branch_chevron() == ""
