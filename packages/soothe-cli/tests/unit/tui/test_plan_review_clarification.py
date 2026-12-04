"""Plan-review clarification widget (plan_mode_review) — unified widget tests.

Plan-review and tool-approval HITL gates render through
``StructuredAskUserWidget`` with ``allow_custom=False`` and prefilled
options (Approve / Refine or Edit / Reject).
"""

from __future__ import annotations

import pytest
from textual.app import App, ComposeResult
from textual.containers import Container, Vertical, VerticalScroll
from textual.widgets import Static

from soothe_cli.commands.binding import message_from_widget
from soothe_cli.tui.widgets.approval_dock import ApprovalDockBar
from soothe_cli.tui.widgets.messages.structured_ask_user import (
    StructuredAskUserWidget,
    _strip_plan_frontmatter,
    _truncate_tool_arg,
)

# ---------------------------------------------------------------------------
# Frontmatter helper (moved from clarification.py)
# ---------------------------------------------------------------------------


def test_strip_plan_frontmatter_removes_yaml() -> None:
    raw = "---\nstatus: draft\n---\n\n# Plan\n\nDo the thing.\n"
    assert _strip_plan_frontmatter(raw) == "# Plan\n\nDo the thing."


def test_strip_plan_frontmatter_passthrough() -> None:
    assert _strip_plan_frontmatter("# Already clean") == "# Already clean"


# ---------------------------------------------------------------------------
# Wire content helper (unchanged — lives in _execution.py)
# ---------------------------------------------------------------------------


def test_clarification_wire_content_plan_review() -> None:
    from soothe_cli.tui.app._execution import clarification_wire_content

    assert clarification_wire_content(["Reject", ""]) == "Plan review: Reject"
    assert clarification_wire_content(["Approve", ""]) == "Plan review: Approve"
    assert (
        clarification_wire_content(["Refine", "narrow scope"])
        == "Plan review: Refine — narrow scope"
    )
    assert clarification_wire_content(["auth flows"]) == "auth flows"
    assert clarification_wire_content(["a", "b"]) == "A1: a | A2: b"


def test_plan_review_refine_wire_content_with_comments() -> None:
    from soothe_cli.tui.app._execution import clarification_wire_content

    assert clarification_wire_content(["Refine", "tighten scope to auth"]) == (
        "Plan review: Refine — tighten scope to auth"
    )
    assert clarification_wire_content(["Reject", ""]) == "Plan review: Reject"


def test_tool_approval_wire_content_multi_tool_not_refinement() -> None:
    """A second decision slot is never rendered as refinement prose.

    Regression: multi-tool gates send one decision per tool, so
    ``["Approve", "Reject"]`` used to summarize as
    "Tool approval: Approve — Reject" (reading the second tool's decision
    as if it were comment text on the first).
    """
    from soothe_cli.tui.app._execution import clarification_wire_content

    # Single decision keeps the stable header (no origin → legacy default).
    assert clarification_wire_content(["Approve"]) == "Plan review: Approve"
    assert clarification_wire_content(["Approve", ""], origin_node="tool_approval") == (
        "Tool approval: Approve"
    )
    # Multi-tool batch: per-answer summary, not a bogus refinement.
    assert (
        clarification_wire_content(["Approve", "Reject"], origin_node="tool_approval")
        == "A1: Approve | A2: Reject"
    )
    # "Edit" is dead: the host never emits it, so it is no longer a selector
    # action and falls through to the per-answer summary (Rule 19).
    assert clarification_wire_content(
        ["Edit", "drop the --force"], origin_node="tool_approval"
    ) == ("A1: Edit | A2: drop the --force")


def test_tool_approval_wire_content_remember() -> None:
    """IG-797: the remember action is a first-class tool-approval
    decision — header format matches plain approve, never refinement."""
    from soothe_cli.tui.app._execution import clarification_wire_content

    assert clarification_wire_content(["Approve & remember", ""], origin_node="tool_approval") == (
        "Tool approval: Approve & remember"
    )
    # Multi-tool batch mixing remember with a plain decision.
    assert (
        clarification_wire_content(["Approve & remember", "Reject"], origin_node="tool_approval")
        == "A1: Approve & remember | A2: Reject"
    )


# ---------------------------------------------------------------------------
# Widget fixtures
# ---------------------------------------------------------------------------

_PLAN_REVIEW_Q = {
    "question": "Action for this plan: Approve, Reject, or Refine?",
    "header": "Plan review",
    "options": [
        {"label": "Approve", "description": "Accept the plan and proceed."},
        {"label": "Reject", "description": "Reject the plan and terminate this goal."},
        {"label": "Refine", "description": "Request changes with refinement instructions."},
    ],
}

_TOOL_APPROVAL_Q = {
    "question": "Approve read_file (path=/tmp/x)?",
    "header": "Approve read_file (path=/tmp/x)",
    "options": [
        {"label": "Approve", "description": "Allow this tool call."},
        {"label": "Edit", "description": "Revise the tool args."},
        {"label": "Reject", "description": "Deny this tool call."},
    ],
}


def _make_plan_review_widget(**kwargs) -> StructuredAskUserWidget:
    defaults = dict(
        step_id="plan_mode_review",
        questions=[_PLAN_REVIEW_Q],
        origin_node="plan_mode_review",
        allow_custom=False,
        comment_option_index=2,
    )
    defaults.update(kwargs)
    return StructuredAskUserWidget(**defaults)


def _make_tool_approval_widget(**kwargs) -> StructuredAskUserWidget:
    defaults = dict(
        step_id="tool_approval",
        questions=[_TOOL_APPROVAL_Q],
        origin_node="tool_approval",
        allow_custom=False,
        comment_option_index=1,
    )
    defaults.update(kwargs)
    return StructuredAskUserWidget(**defaults)


class _WidgetApp(App[None]):
    """Minimal harness mounting a single StructuredAskUserWidget."""

    def __init__(self, widget: StructuredAskUserWidget) -> None:
        super().__init__()
        self._widget = widget
        self.submitted: list[StructuredAskUserWidget.Submitted] = []

    def compose(self) -> ComposeResult:
        yield self._widget

    def on_structured_ask_user_widget_submitted(
        self, event: StructuredAskUserWidget.Submitted
    ) -> None:
        self.submitted.append(event)


# ---------------------------------------------------------------------------
# Path footer
# ---------------------------------------------------------------------------


def test_merged_question_header_carries_saved_path() -> None:
    """Plan review merges the former `Plan saved to: …` footer into the
    question header; a memory-only plan keeps the bare header."""
    with_path = _make_plan_review_widget(
        body_path="/tmp/plans/x.md",
        body_markdown="# Plan",
    )
    assert with_path._merged_question_header() == "Plan review: (saved to /tmp/plans/x.md)"
    memory = _make_plan_review_widget()
    assert memory._merged_question_header() == "Plan review"


# ---------------------------------------------------------------------------
# Serialization (message_from_widget)
# ---------------------------------------------------------------------------


def test_widget_to_message_serializes_plan_review() -> None:
    from soothe_client.display.transcript_types import MessageType

    from soothe_cli.commands.binding import message_to_widget

    widget = _make_plan_review_widget(
        body_path="/tmp/x.md",
        body_markdown="# Plan",
        id="clarify-test",
    )
    data = message_from_widget(widget)
    assert data.type == MessageType.PLAN_REVIEW
    assert data.plan_review_action == ""
    assert "Plan review" in data.content
    assert "awaiting" in data.content.lower()
    assert data.plan_markdown == "# Plan"
    assert data.plan_path == "/tmp/x.md"
    assert data.plan_origin_node == "plan_mode_review"
    assert data.plan_review_comments is None

    restored = message_to_widget(data)
    assert isinstance(restored, StructuredAskUserWidget)
    assert restored._submitted is False
    assert len(restored._questions) == 1
    assert restored._body_markdown == "# Plan"
    assert restored._body_path == "/tmp/x.md"
    assert restored._comment_option_index == 2


def test_pending_multi_tool_card_stays_non_interactive() -> None:
    """A pending multi-tool gate restores as plain text, not a 1-question card.

    The single-question restore shape cannot represent one question per
    tool; an interactive restored card would submit one answer for N tools
    (the host maps unanswered tools to the fail-safe reject).
    """
    from soothe_client.display.transcript_types import MessageType

    from soothe_cli.commands.binding import message_to_widget

    widget = _make_multi_tool_widget(id="clarify-multi-pending")
    data = message_from_widget(widget)
    assert data.type == MessageType.APP
    assert "2 tools" in data.content
    restored = message_to_widget(data)
    assert not isinstance(restored, StructuredAskUserWidget)


def test_widget_to_message_serializes_answered_plan_review_refine() -> None:
    from soothe_client.display.transcript_types import MessageType

    from soothe_cli.commands.binding import message_to_widget

    widget = _make_plan_review_widget(
        body_path="/tmp/x.md",
        body_markdown="# Plan\n\nDo things.",
        id="clarify-answered",
    )
    widget._submitted = True
    widget._answers = ["Refine", "将plan翻译成中文"]
    data = message_from_widget(widget)
    assert data.type == MessageType.PLAN_REVIEW
    assert data.plan_review_action == "Refine"
    assert data.plan_review_comments == "将plan翻译成中文"
    assert data.plan_markdown == "# Plan\n\nDo things."
    assert data.plan_path == "/tmp/x.md"
    assert data.plan_origin_node == "plan_mode_review"

    # Round-trip: deserialize back to a widget in answered state.
    restored = message_to_widget(data)
    assert isinstance(restored, StructuredAskUserWidget)
    assert restored._submitted is True
    assert restored._answers == ["Refine", "将plan翻译成中文"]
    assert restored._body_markdown == "# Plan\n\nDo things."


def test_widget_to_message_serializes_answered_plan_review_approve() -> None:
    from soothe_client.display.transcript_types import MessageType

    widget = _make_plan_review_widget(
        body_markdown="# Plan",
        id="clarify-approved",
    )
    widget._submitted = True
    widget._answers = ["Approve", ""]
    data = message_from_widget(widget)
    assert data.type == MessageType.PLAN_REVIEW
    assert data.plan_review_action == "Approve"
    assert data.plan_review_comments is None
    assert "approved" in data.content.lower()


# ---------------------------------------------------------------------------
# Interactive: approve / reject / refine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_review_approve_submits_immediately() -> None:
    widget = _make_plan_review_widget(
        body_path="/ws/.soothe/plans/demo.md",
        body_markdown="---\nstatus: draft\n---\n\n# Optimize deps\n\nStep 1.\n",
        id="clarify-approve",
    )
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert (
            widget._merged_question_header() == "Plan review: (saved to /ws/.soothe/plans/demo.md)"
        )
        # Select Approve (option 0) and confirm — HITL immediate-submit.
        widget.action_confirm()
        await pilot.pause()
        assert len(app.submitted) == 1
        assert app.submitted[0].answers == ["Approve"]


@pytest.mark.asyncio
async def test_plan_review_reject_submits_immediately() -> None:
    widget = _make_plan_review_widget(
        body_markdown="# Plan\n\nBody.\n",
        id="clarify-reject",
    )
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Navigate to Reject (option 1) and confirm.
        widget.action_next_option()  # highlight 1 (Reject)
        widget.action_confirm()
        await pilot.pause()
        assert len(app.submitted) == 1
        assert app.submitted[0].answers == ["Reject"]


@pytest.mark.asyncio
async def test_plan_review_refine_with_comments() -> None:
    widget = _make_plan_review_widget(
        body_markdown="# Plan\n\nBody.\n",
        id="clarify-refine",
    )
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Navigate to Refine (option 2).
        widget.action_next_option()  # Reject
        widget.action_next_option()  # Refine
        widget.action_confirm()  # selects Refine → focuses comment input
        await pilot.pause()
        assert len(app.submitted) == 0  # not submitted yet
        # Type refinement comments and press Enter.
        comment_input = widget.query_one("#saq-comment-input")
        comment_input.value = "narrow scope to auth"
        comment_input.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.submitted) == 1
        assert app.submitted[0].answers[0] == "Refine"
        assert "narrow scope to auth" in app.submitted[0].answers[1]


@pytest.mark.asyncio
async def test_comment_input_inline_beside_refine_option() -> None:
    """The HITL comment input is rendered inside a Horizontal beside the
    Refine option, not as a standalone element below all options."""
    from textual.containers import Horizontal

    widget = _make_plan_review_widget(
        body_markdown="# Plan",
        id="clarify-inline-comment",
    )
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        comment_input = w.query_one("#saq-comment-input")
        # The parent of the comment input should be a Horizontal with the
        # saq-option-with-comment class — it's inline beside the option.
        parent = comment_input.parent
        assert isinstance(parent, Horizontal)
        assert parent.has_class("saq-option-with-comment")
        # The option Static (saq-opt-2 = Refine) is a sibling in the same row.
        opt_2 = w.query_one("#saq-opt-2")
        assert opt_2.parent is parent


# ---------------------------------------------------------------------------
# Plan body rendering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_review_body_preview_is_bounded_and_scrollable() -> None:
    """The plan body preview is a bounded, internally scrollable region with
    a readable minimum height.

    Historical bugs: (1) the preview grew with the plan body, pushing the
    option rows below the approval dock's visible region (options unreachable
    — the global stylesheet hides scrollbars) and inflating the docked bottom
    container so the chat input drifted off the screen bottom; (2) a
    scrollable `height: auto` child resolved to its *minimum* content height
    while the dock measured its auto-height children, crushing short plans to
    a few unreadable lines with no min-height floor.
    """
    css = StructuredAskUserWidget.DEFAULT_CSS
    block = css.split("StructuredAskUserWidget .saq-body-box {")[1].split("}")[0]
    decls = [line.strip() for line in block.splitlines() if ";" in line]
    # A min-height floor keeps short plans readable; the matching cap keeps
    # long plans bounded and scrolling once content exceeds the region.
    assert "min-height: 24;" in decls
    assert "max-height: 40;" in decls
    assert "overflow-y: auto;" in decls
    # vh units must not appear in declarations: they do not resolve while the
    # auto-height docked container measures its children (inflates it).
    # (Percentages in colour alphas are fine.)
    assert all("vh" not in d for d in decls)

    long_plan = "# Solution\n\n" + "\n".join(f"- step {i}" for i in range(60))
    widget = _make_plan_review_widget(
        body_path="/ws/.soothe/plans/demo.md",
        body_markdown=long_plan,
        id="clarify-full-body",
    )
    app = _WidgetApp(widget)
    async with app.run_test():
        w = app.query_one(StructuredAskUserWidget)
        assert list(w.query(VerticalScroll)) == []
        body = w.query_one(".saq-body")
        rendered = str(getattr(body, "renderable", "") or "")
        assert "step 0" in rendered or "step 59" in rendered or body.display


@pytest.mark.asyncio
async def test_restored_submitted_widget_renders_plan_body() -> None:
    """History-restored submitted cards hydrate the plan body on mount.

    Regression: ``message_to_widget`` reconstructs answered plan-review
    cards with ``_submitted`` already True; ``on_mount`` used to skip
    ``_render_plan_body`` in that state, so expanding the answered card's
    plan-body toggle revealed an empty bordered box.
    """
    widget = _make_plan_review_widget(
        body_markdown="# Plan\n\nDo things.",
        id="clarify-restored",
    )
    widget._submitted = True
    widget._answers = ["Approve", ""]
    widget.add_class("is-submitted")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        body = app.query_one(".saq-body", Static)
        # The body must carry rendered content (markdown render or plain
        # text) — the old bug left it an empty Static.
        renderable = getattr(getattr(body, "visual", None), "renderable", None)
        rendered = str(renderable if renderable is not None else getattr(body, "visual", ""))
        assert rendered.strip()
        # Expand toggle is present in the answered view.
        app.query_one(".saq-expand-toggle", Static)


@pytest.mark.asyncio
async def test_plan_review_body_preview_has_min_height_and_scrolls_when_over() -> None:
    """Short plans never collapse below the floor; long plans scroll.

    Regression: without a min-height floor, a scrollable `height: auto`
    preview was crushed to its minimum content height during the dock's
    auto-height measurement. The min/max pair pins the region to a fixed
    readable size and defers overflow to the internal scrollbar.
    """
    short = _make_plan_review_widget(
        body_markdown="# Plan\n\nDo things.",
        id="clarify-short-body",
    )
    app = _WidgetApp(short)
    async with app.run_test(size=(80, 44)) as pilot:
        await pilot.pause()
        box = app.query_one(".saq-body-box", Vertical)
        assert box.region.height == 24  # min-height floor, not crushed
        assert box.max_scroll_y == 0  # fits without scrolling

    long_plan = "# Plan\n\n" + "\n".join(f"- step {i}" for i in range(60))
    long_widget = _make_plan_review_widget(
        body_markdown=long_plan,
        id="clarify-long-body",
    )
    app2 = _WidgetApp(long_widget)
    async with app2.run_test(size=(80, 60)) as pilot:
        await pilot.pause()
        box = app2.query_one(".saq-body-box", Vertical)
        assert box.region.height == 40  # capped at the preview cap
        assert box.max_scroll_y > 0  # scrollable when content exceeds it


def test_approval_dock_css_has_no_viewport_relative_caps() -> None:
    """The dock must cap itself in absolute rows, never vh/%.

    vh caps do not resolve while #bottom-app-container measures its
    auto-height children: the container is sized by the card's unclamped
    height and the chat input ends up floating above dead space instead of
    sticking to the screen bottom (plus the 40vh cap clipped the option rows
    out of the dock's visible region).
    """
    from soothe_cli.tui.widgets.approval_dock import ApprovalDockBar

    css = ApprovalDockBar.DEFAULT_CSS
    block = css.split("ApprovalDockBar {")[1].split("}")[0]
    decls = [line.strip() for line in block.splitlines() if ";" in line]
    assert "max-height: 56;" in decls
    assert "overflow-y: auto;" in decls
    assert "scrollbar-visibility: visible;" in decls
    assert all("vh" not in d and "%" not in d for d in decls)


def test_app_css_keeps_dock_and_plan_preview_scrollbars_visible() -> None:
    """The global hidden-scrollbar rule must not hide the dock/preview scroll."""
    from pathlib import Path

    css = (Path(__file__).resolve().parents[3] / "src/soothe_cli/tui/app/app.tcss").read_text(
        encoding="utf-8"
    )
    assert "ApprovalDockBar," in css
    assert "StructuredAskUserWidget .saq-body-box {" in css
    block = css.split("ApprovalDockBar,")[1].split("}")[0]
    assert "scrollbar-visibility: visible" in block


class _DockLayoutApp(App[None]):
    """Harness mirroring the real screen layout: chat + docked bottom chrome."""

    def __init__(self, widget: StructuredAskUserWidget) -> None:
        super().__init__()
        self.card = widget
        self.dock = ApprovalDockBar(id="approval-dock")

    CSS = """
    Screen { layout: vertical; }
    #chat { height: 1fr; }
    #bottom-app-container {
        dock: bottom; height: auto; width: 100%; max-height: 100%;
        margin-bottom: 1;
    }
    #thinking-status { height: auto; }
    #input-area { height: 3; }
    #status-bar { height: 1; }
    ApprovalDockBar,
    StructuredAskUserWidget .saq-body-box {
        scrollbar-visibility: visible;
        scrollbar-size-vertical: 1;
    }
    """

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="chat"):
            yield Static("transcript")
        with Container(id="bottom-app-container"):
            yield self.dock
            with Container(id="thinking-status"):
                yield Static("tip")
            yield Static("input", id="input-area")
            yield Static("status", id="status-bar")


@pytest.mark.asyncio
async def test_plan_review_card_keeps_options_visible_in_dock() -> None:
    """Regression: docked plan-review card keeps options + footer visible.

    The dock clamps itself to the live viewport so the card's interactive
    rows are inside the dock's visible region (or scroll-reachable on very
    small terminals) and the status bar stays flush with the screen bottom.
    """

    long_plan = "\n".join(f"- plan step {i}: do something useful" for i in range(60))
    widget = _make_plan_review_widget(
        body_path="/ws/.soothe/plans/demo.md",
        body_markdown=long_plan,
        id="clarify-dock-geometry",
    )
    app = _DockLayoutApp(widget)
    async with app.run_test(size=(80, 64)) as pilot:
        await pilot.pause()
        await app.dock.push_card(app.card)
        await pilot.pause()
        await pilot.pause()
        dock = app.dock
        status = app.query_one("#status-bar")
        screen_h = app.screen.size.height
        dock_region = dock.region
        dock_visible_bottom = dock_region.y + dock_region.height
        for sel in ("#saq-opt-0", "#saq-opt-2", ".saq-footer"):
            row = app.query_one(sel)
            assert dock_region.y <= row.region.y, f"{sel} above the dock"
            assert row.region.y + row.region.height <= dock_visible_bottom, (
                f"{sel} clipped below the dock's visible region"
            )
        assert status.region.y + status.region.height == screen_h - 1
        body_box = app.query_one(".saq-body-box", Vertical)
        # Bounded to the preview cap (40) so options stay inside the dock's
        # visible region on this terminal; long plans scroll internally.
        # Smaller terminals fall back to the dock's scrollbar (see
        # test_plan_review_card_scroll_reachable_on_small_terminal).
        assert body_box.region.height == 40


@pytest.mark.asyncio
async def test_plan_review_card_scroll_reachable_on_small_terminal() -> None:
    """On a 24-row terminal the dock scrolls (visible scrollbar) instead of
    silently clipping the interactive rows."""
    long_plan = "\n".join(f"- plan step {i}: do something useful" for i in range(20))
    widget = _make_plan_review_widget(
        body_path="/ws/.soothe/plans/demo.md",
        body_markdown=long_plan,
        id="clarify-dock-small",
    )
    app = _DockLayoutApp(widget)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        await app.dock.push_card(app.card)
        await pilot.pause()
        await pilot.pause()
        dock = app.dock
        assert dock.max_scroll_y > 0
        footer = app.query_one(".saq-footer")
        # Scrolling to the bottom brings the footer inside the visible region.
        dock.scroll_end(animate=False)
        await pilot.pause()
        region = dock.region
        assert region.y <= footer.region.y < region.y + region.height


@pytest.mark.asyncio
async def test_plan_review_answered_tree_expand_via_enter() -> None:
    from textual.containers import Vertical

    widget = _make_plan_review_widget(
        body_path="/ws/.soothe/plans/demo.md",
        body_markdown="# Plan\n\nDo things.",
        id="clarify-expand",
    )
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        w = app.query_one(StructuredAskUserWidget)
        # Submit with Approve.
        w.action_confirm()
        await pilot.pause()
        assert w._submitted is True
        box = w.query_one(".saq-body-box", Vertical)
        assert w._body_expanded is False
        assert not box.has_class("is-expanded")
        # Enter toggles body expand.
        w.focus()
        await pilot.pause()
        await pilot.press("enter")
        assert w._body_expanded is True
        assert box.has_class("is-expanded")
        await pilot.press("enter")
        assert w._body_expanded is False
        assert not box.has_class("is-expanded")


@pytest.mark.asyncio
async def test_plan_review_answered_tree_expand_via_click() -> None:
    from textual.containers import Vertical

    widget = _make_plan_review_widget(
        body_markdown="# Plan\n\nDo things.",
        id="clarify-click-expand",
    )
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        w = app.query_one(StructuredAskUserWidget)
        w.action_confirm()
        await pilot.pause()
        box = w.query_one(".saq-body-box", Vertical)
        assert w._body_expanded is False
        # Click toggles body expand.
        await pilot.click(".saq-body-box")
        await pilot.pause()
        assert w._body_expanded is True
        assert box.has_class("is-expanded")


# ---------------------------------------------------------------------------
# Tool approval
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_approval_title() -> None:
    widget = _make_tool_approval_widget(id="clarify-tool")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        title = w._tool_approval_title()
        assert "read_file" in title
        assert "Approve tool" in title


# ---------------------------------------------------------------------------
# Tool approval title — command arg truncation
# ---------------------------------------------------------------------------


def test_truncate_tool_arg_passthrough_when_short() -> None:
    """Short args are returned unchanged."""
    body = "read_file (path=/tmp/x)"
    assert _truncate_tool_arg(body) == body


def test_truncate_tool_arg_no_parens_unchanged() -> None:
    """Bodies without a parenthesized arg pass through unchanged."""
    assert _truncate_tool_arg("read_file") == "read_file"
    assert _truncate_tool_arg("") == ""


def test_truncate_tool_arg_truncates_long_command() -> None:
    """Long command args are shortened to a preview with ellipsis."""
    long_cmd = (
        "cd /var/lib/soothe/workspaces/Workspace/soothe "
        "&& git status && git diff --stat && git log --oneline -5 "
        "&& echo 'all done here'"
    )
    # Longer than the preview cap.
    assert len(long_cmd) > 80
    body = f"run_command (command={long_cmd})"
    out = _truncate_tool_arg(body)
    # Tool name preserved.
    assert out.startswith("run_command (command=")
    # Wrapped in parens and ends with an ellipsis preview.
    assert out.endswith(")")
    assert out.endswith("…)")
    assert long_cmd not in out
    # Preview arg (between the last "(" and the final ")") stays within cap.
    arg = out[out.rfind("(") + 1 : -1]
    assert len(arg) <= 80


def test_truncate_tool_arg_preserves_multi_paren_arg() -> None:
    """Only the final parenthesized group is treated as the arg wrapper.

    A command that itself contains parens (e.g. ``$(...)``) is truncated as a
    whole — the outermost wrapping parens are what matter.
    """
    inner = "x" * 100  # long
    body = f"run_command (command=echo $(date) {inner})"
    out = _truncate_tool_arg(body)
    assert out.startswith("run_command (")
    assert out.endswith("…)")
    assert len(out) < len(body)


@pytest.mark.asyncio
async def test_tool_approval_title_truncates_long_command() -> None:
    """The full title truncates a long command arg to a brief preview."""
    long_cmd = (
        "cd /var/lib/soothe/workspaces/Workspace/soothe "
        "&& git status && git diff --stat && git log --oneline -5 "
        "&& echo 'all done here'"
    )
    q = {
        "question": f"Approve run_command (command={long_cmd})?",
        "header": f"Approve run_command (command={long_cmd})",
        "options": [
            {"label": "Approve", "description": "Allow this tool call."},
            {"label": "Edit", "description": "Revise the tool args."},
            {"label": "Reject", "description": "Deny this tool call."},
        ],
    }
    widget = _make_tool_approval_widget(id="clarify-tool-long", questions=[q])
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        title = w._tool_approval_title()
        assert title.startswith("Approve tool: run_command (command=")
        assert title.endswith("…)")
        # The full command must not appear verbatim in the title.
        assert long_cmd not in title


@pytest.mark.asyncio
async def test_tool_approval_title_truncates_in_multi_tool_case() -> None:
    """The multi-tool title also truncates the first tool's long command arg."""
    long_cmd = (
        "cd /var/lib/soothe/workspaces/Workspace/soothe "
        "&& git status && git diff --stat && git log --oneline -5 "
        "&& echo 'all done here'"
    )
    q0 = {
        "question": f"Approve run_command (command={long_cmd})?",
        "header": f"Approve run_command (command={long_cmd})",
        "options": [
            {"label": "Approve", "description": "Allow this tool call."},
            {"label": "Edit", "description": "Revise the tool args."},
            {"label": "Reject", "description": "Deny this tool call."},
        ],
    }
    q1 = {
        "question": "Approve read_file (path=/tmp/y)?",
        "header": "Approve read_file (path=/tmp/y)",
        "options": [
            {"label": "Approve", "description": "Allow this tool call."},
            {"label": "Edit", "description": "Revise the tool args."},
            {"label": "Reject", "description": "Deny this tool call."},
        ],
    }
    widget = _make_tool_approval_widget(id="clarify-tool-multi", questions=[q0, q1])
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        title = w._tool_approval_title()
        # Multi-tool prefix and the "(+1 more)" suffix.
        assert title.startswith("Approve 2 tools: run_command (command=")
        assert title.endswith("…) (+1 more)")
        # The full command must not appear verbatim in the title.
        assert long_cmd not in title


@pytest.mark.asyncio
async def test_tool_approval_title_short_command_not_truncated() -> None:
    """A short command arg is shown in full — no spurious ellipsis."""
    q = {
        "question": "Approve run_command (command=git status)?",
        "header": "Approve run_command (command=git status)",
        "options": [
            {"label": "Approve", "description": "Allow this tool call."},
            {"label": "Edit", "description": "Revise the tool args."},
            {"label": "Reject", "description": "Deny this tool call."},
        ],
    }
    widget = _make_tool_approval_widget(id="clarify-tool-short", questions=[q])
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        title = w._tool_approval_title()
        assert title == "Approve tool: run_command (command=git status)"
        assert "…" not in title


@pytest.mark.asyncio
async def test_tool_approval_title_multi_tool_truncates_first() -> None:
    """Multi-tool title truncates the first tool's long arg consistently."""
    long_cmd = "cd /tmp && " + "x" * 100
    q0 = {
        "question": f"Approve run_command (command={long_cmd})?",
        "header": f"Approve run_command (command={long_cmd})",
        "options": [
            {"label": "Approve", "description": "Allow this tool call."},
            {"label": "Edit", "description": "Revise the tool args."},
            {"label": "Reject", "description": "Deny this tool call."},
        ],
    }
    q1 = {
        "question": "Approve read_file (path=/tmp/y)?",
        "header": "Approve read_file (path=/tmp/y)",
        "options": [
            {"label": "Approve", "description": "Allow this tool call."},
            {"label": "Edit", "description": "Revise the tool args."},
            {"label": "Reject", "description": "Deny this tool call."},
        ],
    }
    widget = _make_tool_approval_widget(id="clarify-tool-multi", questions=[q0, q1])
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        title = w._tool_approval_title()
        assert title.startswith("Approve 2 tools: run_command (command=")
        assert title.endswith("…) (+1 more)")
        assert long_cmd not in title


@pytest.mark.asyncio
async def test_tool_approval_approve() -> None:
    widget = _make_tool_approval_widget(id="clarify-tool-approve")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        w.action_confirm()  # Approve (option 0)
        await pilot.pause()
        assert len(app.submitted) == 1
        assert app.submitted[0].answers == ["Approve"]


@pytest.mark.asyncio
async def test_tool_approval_reject() -> None:
    widget = _make_tool_approval_widget(id="clarify-tool-reject")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        w.action_next_option()  # Refine
        w.action_next_option()  # Reject
        w.action_confirm()
        await pilot.pause()
        assert len(app.submitted) == 1
        assert app.submitted[0].answers == ["Reject"]


# ---------------------------------------------------------------------------
# HITL: no "Other" custom row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hitl_no_custom_row() -> None:
    widget = _make_plan_review_widget(id="clarify-no-custom")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        # No custom row, no custom input.
        try:
            w.query_one("#saq-opt-custom")
            assert False, "custom row should not exist for HITL"
        except Exception:
            pass
        try:
            w.query_one("#saq-custom-input")
            assert False, "custom input should not exist for HITL"
        except Exception:
            pass


# ---------------------------------------------------------------------------
# CSS: padding parity with other cards
# ---------------------------------------------------------------------------


def test_stream_cards_use_horizontal_inset_padding() -> None:
    from soothe_cli.tui.widgets.messages.assistant import AssistantMessage
    from soothe_cli.tui.widgets.messages.cognition_step import CognitionStepMessage

    step_css = CognitionStepMessage.DEFAULT_CSS
    assistant_css = AssistantMessage.DEFAULT_CSS
    clarification_css = StructuredAskUserWidget.DEFAULT_CSS
    assert "padding: 0 1;" in step_css
    assert "padding: 0 1;" in assistant_css
    assert "padding: 0 1;" in clarification_css
    assert "border-left:" not in step_css
    # The card *root* rule stays borderless so the prefix dot column aligns
    # across card types. Inner blocks may carry borders — the submit-review
    # recap uses a left accent rule as its review-phase visual cue, and the
    # assistant ``report`` variant adds a left range bar scoped to that class.
    root_rule = clarification_css.split("StructuredAskUserWidget {", 1)[1].split("}", 1)[0]
    assert "border-left:" not in root_rule
    assistant_root_rule = assistant_css.split("AssistantMessage {", 1)[1].split("}", 1)[0]
    assert "border-left:" not in assistant_root_rule


# ---------------------------------------------------------------------------
# Multi-tool approval gates (batched action requests)
# ---------------------------------------------------------------------------


def _multi_tool_questions() -> list[dict]:
    q0 = {
        "question": "Approve run_command (command=git push origin main)?",
        "header": "Approve run_command (command=git push origin main)",
        "options": [
            {"label": "Approve", "description": "Allow this tool call."},
            {"label": "Reject", "description": "Deny this tool call."},
        ],
    }
    q1 = {
        "question": "Approve write_file (path=/tmp/out.txt)?",
        "header": "Approve write_file (path=/tmp/out.txt)",
        "options": [
            {"label": "Approve", "description": "Allow this tool call."},
            {"label": "Reject", "description": "Deny this tool call."},
        ],
    }
    return [q0, q1]


def _make_multi_tool_widget(**kwargs) -> StructuredAskUserWidget:
    defaults = dict(
        step_id="tool-approval-multi",
        questions=_multi_tool_questions(),
        origin_node="tool_approval",
        allow_custom=False,
        comment_option_index=None,
    )
    defaults.update(kwargs)
    return StructuredAskUserWidget(**defaults)


@pytest.mark.asyncio
async def test_multi_tool_first_confirm_does_not_submit() -> None:
    """Selecting a decision on the first tool must NOT finalize the gate.

    Regression: the HITL immediate-submit path finalized on the first
    selection, leaving the remaining tools' answers empty — which the host
    maps to the fail-safe reject. Approving tool 1 silently rejected
    tools 2..N.
    """
    widget = _make_multi_tool_widget(id="clarify-tool-multi-live")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        w.action_confirm()  # Approve tool 1 (default highlight)
        await pilot.pause()
        assert len(app.submitted) == 0
        # Auto-advanced to the second tool's tab.
        assert w._current_q == 1
        assert w._selected.get(0) == 0


@pytest.mark.asyncio
async def test_multi_tool_per_tool_decisions_submitted_after_review() -> None:
    """Each tool gets its own decision; Enter on the recap submits all of them."""
    widget = _make_multi_tool_widget(id="clarify-tool-multi-per")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        w.action_confirm()  # Q0: Approve → auto-advance
        w.action_next_option()  # Q1 highlight Reject
        w.action_confirm()  # Q1: Reject → review opens
        assert w._submit_review_open is True
        w.action_confirm()  # Enter on recap finalizes
        await pilot.pause()
        assert w._submitted is True
        assert len(app.submitted) == 1
        assert app.submitted[0].answers == ["Approve", "Reject"]


@pytest.mark.asyncio
async def test_multi_tool_enter_approves_all_defaults() -> None:
    """Repeated Enter (default highlight = Approve) approves every tool."""
    widget = _make_multi_tool_widget(id="clarify-tool-multi-all")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        w.action_confirm()  # Q0
        w.action_confirm()  # Q1 → review opens
        w.action_confirm()  # finalize
        await pilot.pause()
        assert app.submitted[0].answers == ["Approve", "Approve"]


@pytest.mark.asyncio
async def test_multi_tool_tabs_show_short_tool_labels() -> None:
    """Tab rows show the short tool name, not the full approval header."""
    widget = _make_multi_tool_widget(id="clarify-tool-multi-tabs")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        tab0 = str(w.query_one("#saq-tab-0").render())
        tab1 = str(w.query_one("#saq-tab-1").render())
        assert "run_command" in tab0
        assert "write_file" in tab1
        # The long command arg must not blow out the tab bar.
        assert "git push origin main" not in tab0


@pytest.mark.asyncio
async def test_multi_tool_collapsed_history_shows_per_tool_rows() -> None:
    """After submit, the collapsed card lists one decision row per tool."""
    widget = _make_multi_tool_widget(id="clarify-tool-multi-hist")
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        w.action_confirm()  # Q0: Approve
        w.action_next_option()
        w.action_confirm()  # Q1: Reject
        w.action_confirm()  # finalize
        await pilot.pause()
        rows = [str(r.render()) for r in w.query(".saq-answered-row")]
        assert any("run_command" in r and "Approved" in r for r in rows)
        assert any("write_file" in r and "Rejected" in r for r in rows)


def test_widget_to_message_serializes_multi_tool_remember() -> None:
    """IG-797: an 'Approve & remember' decision serializes with the
    loop-grant marker instead of collapsing into a plain approve."""
    widget = _make_multi_tool_widget(id="clarify-tool-multi-remember")
    widget._submitted = True
    widget._answers = ["Approve & remember", "Reject"]
    data = message_from_widget(widget)
    assert "run_command approved (remember)" in data.content
    assert "write_file rejected" in data.content


def test_widget_to_message_serializes_single_tool_remember() -> None:
    """Single-tool remember approval notes the loop grant in the content."""
    widget = _make_multi_tool_widget(
        id="clarify-tool-single-remember",
        questions=[_multi_tool_questions()[0]],
    )
    widget._submitted = True
    widget._answers = ["Approve & remember"]
    data = message_from_widget(widget)
    assert "loop grant recorded" in data.content
    assert data.plan_review_action == "Approve & remember"


def test_widget_to_message_serializes_multi_tool_history() -> None:
    """Hydrated history keeps the per-tool decisions instead of one action."""
    widget = _make_multi_tool_widget(id="clarify-tool-multi-bind")
    widget._submitted = True
    widget._answers = ["Approve", "Reject"]
    data = message_from_widget(widget)
    assert "run_command approved" in data.content
    assert "write_file rejected" in data.content


def test_widget_to_message_serializes_multi_tool_awaiting_state() -> None:
    """Awaiting-state hydration names the tool count."""
    widget = _make_multi_tool_widget(id="clarify-tool-multi-wait")
    data = message_from_widget(widget)
    assert "2 tools" in data.content


@pytest.mark.asyncio
async def test_multi_tool_comment_enter_does_not_finalize_early() -> None:
    """Enter in a comment field must not submit a gate with unanswered tools."""
    from unittest.mock import MagicMock

    widget = _make_multi_tool_widget(id="clarify-tool-multi-comment", comment_option_index=1)
    app = _WidgetApp(widget)
    async with app.run_test() as pilot:
        await pilot.pause()
        w = app.query_one(StructuredAskUserWidget)
        assert w._comment_input is not None
        w._comment_input.value = "drop the force flag"
        event = MagicMock()
        event.input = w._comment_input
        w._on_input_submitted(event)
        await pilot.pause()

        assert len(app.submitted) == 0
        assert w._selected.get(0) == 1
        assert w._current_q == 1
