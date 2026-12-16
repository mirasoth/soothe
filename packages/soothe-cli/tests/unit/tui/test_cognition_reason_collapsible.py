"""CognitionReasonMessage collapsible last-agent-message branch."""

from __future__ import annotations

import pytest
from textual.app import App, ComposeResult
from textual.content import Content

from soothe_cli.display import theme
from soothe_cli.display.card import _card_item_indent
from soothe_cli.display.tool_display import display_width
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


def _branch_content(card: CognitionReasonMessage) -> Content:
    """Rendered branch content (plain indented lines, gray tone)."""
    rendered = card._render_branch()
    assert isinstance(rendered, Content)
    return rendered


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
async def test_click_on_branch_body_collapses() -> None:
    """Clicks on the expanded branch body collapse it — long agent messages hide with one click."""
    async with _ReasonCardHarnessApp(**_REPORT_KWARGS).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()

        # Expand via the title row.
        await pilot.click("#cognition-plan-header")
        await pilot.pause()
        assert card._branch_expanded is True

        # Click on the branch body itself — collapses back.
        await pilot.click("#cognition-plan-branch")
        await pilot.pause()
        assert card._branch_expanded is False
        assert card._branch_widget is not None
        assert card._branch_widget.display is False

        # Clicking the branch region while collapsed toggles it open again
        # (the click lands on the card container within the collapsed
        # branch's region only when visible; use the title row to re-expand
        # and verify the body click toggles repeatedly).
        await pilot.click("#cognition-plan-header")
        await pilot.pause()
        assert card._branch_expanded is True
        await pilot.click("#cognition-plan-branch")
        await pilot.pause()
        assert card._branch_expanded is False


@pytest.mark.asyncio
async def test_branch_renders_plain_indented_lines() -> None:
    """The branch renders each line plain-space-indented, no tree gutter or circle glyph."""
    async with _ReasonCardHarnessApp(
        status="",
        iteration=2,
        plan_action="",
        assessment_reasoning="",
        plan_reasoning="I finished the first step.",
        last_agent_message="First line of the agent message.\nSecond line follows.",
    ).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()

        rendered = _branch_content(card)
        plain = rendered.plain
        g = get_glyphs()
        indent = _card_item_indent(card._chevron_indent())
        # The first row is the blank separator below the title; the message
        # lines follow it.
        lines = plain.splitlines()[1:]
        assert len(lines) == 2
        for ln in lines:
            assert ln.startswith(indent)
            # No tree gutter glyph and no circle marker on any line.
            assert not ln.lstrip().startswith(g.output_prefix)
            assert g.circle_empty not in ln
        assert lines[0].endswith("First line of the agent message.")
        assert lines[1].endswith("Second line follows.")


@pytest.mark.asyncio
async def test_branch_leads_with_blank_line_below_title() -> None:
    """A blank line separates the title summary from the agent message branch.

    The branch is expanded below the title row; without the leading blank
    line the first message line visually merges into the title summary.
    """
    async with _ReasonCardHarnessApp(**_REPORT_KWARGS).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()

        rendered = _branch_content(card)
        plain = rendered.plain
        # The rendered branch starts with a newline so the first visible row
        # under the title is blank; the message text starts on the next row.
        assert plain.startswith("\n")
        assert plain.splitlines()[1].endswith("The grep found 3 matches in binding.py.")


@pytest.mark.asyncio
async def test_branch_uses_secondary_gray_tone() -> None:
    """Branch lines are styled with the secondary gray tone, not foreground."""
    async with _ReasonCardHarnessApp(**_REPORT_KWARGS).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()

        rendered = _branch_content(card)
        # Every styled span on the branch carries the dim/secondary style —
        # the same tone as the step-completed footer line, distinct from the
        # foreground title summary.
        styles = {span.style for span in rendered.spans if span.style}
        assert styles
        assert all(style == theme.SECONDARY_TEXT_STYLE or "dim" in str(style) for style in styles)


@pytest.mark.asyncio
async def test_branch_empty_message_renders_empty_content() -> None:
    """An empty last agent message renders empty content (no gutter lines)."""
    async with _ReasonCardHarnessApp(
        status="continue",
        iteration=1,
        plan_action="new",
        assessment_reasoning="Progress looks good.",
        plan_reasoning="",
    ).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()
        rendered = card._render_branch()
        assert isinstance(rendered, Content)
        assert rendered.plain == ""


@pytest.mark.asyncio
async def test_chevron_leads_title_row() -> None:
    """The chevron sits at the left edge, ahead of the dot and the title body."""
    g = get_glyphs()
    async with _ReasonCardHarnessApp(**_REPORT_KWARGS).run_test() as pilot:
        card = pilot.app.card
        await pilot.pause()
        assert card._chevron_widget is not None
        assert card._dot_widget is not None
        assert card._body_widget is not None
        assert card._chevron_widget.region.x < card._dot_widget.region.x
        assert card._dot_widget.region.x < card._body_widget.region.x
        assert str(card._chevron_widget.content).strip() == g.expand
        assert card._chevron_indent() == _chevron_column_width(g)


def _chevron_column_width(g: object) -> int:
    """Width of the chevron glyph plus its one-column gap."""
    return display_width(g.expand) + 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_chevron_reflects_state() -> None:
    """The left-edge chevron shows `▶` collapsed and `▼` expanded."""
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
