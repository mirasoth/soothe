"""Cognition reason (plan) message widget."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.events import Click
from textual.widgets import Static

from soothe_cli.display import theme
from soothe_cli.display.card import (
    _assemble_card_header,
    _card_dot_prefix_content,
    _card_item_indent,
)
from soothe_cli.display.error_text import condense_error_text
from soothe_cli.display.markdown_theme import ThemedMarkdownRenderer, resolve_markdown_theme_parts
from soothe_cli.settings import get_glyphs
from soothe_cli.tui.widgets.clipboard import screen_has_text_selection

if TYPE_CHECKING:
    from textual.app import ComposeResult


class _ReasonMarkdownBody(Static):
    """Static body that renders reason text as themed Markdown."""

    DEFAULT_CSS = """
    _ReasonMarkdownBody {
        padding: 0;
        margin: 0;
        width: 1fr;
        height: auto;
    }
    """


class _ReasonBranchBody(Static):
    """Static body that renders the last agent message branch."""

    DEFAULT_CSS = """
    _ReasonBranchBody {
        padding: 0;
        margin: 0;
        width: 1fr;
        height: auto;
    }
    """


class _ReasonChevron(Static):
    """Title-row chevron marking the branch state (`▶` collapsed, `▼` expanded)."""

    DEFAULT_CSS = """
    _ReasonChevron {
        width: auto;
        height: auto;
        padding: 0;
        margin: 0;
    }
    """


class CognitionReasonMessage(Vertical):
    """Single card for plan assessment and plan reasoning.

    Header uses the same stateful prefix glyph plus foreground body as `CognitionStepMessage`.

    The body is rendered as themed Markdown (headings, lists, code spans,
    emphasis) via the active markdown theme preset, so multi-line reasoning
    with Markdown formatting (e.g. numbered subtask lists) renders properly
    instead of as a single plain-text line.

    Step-completion cards carry the step's last agent message
    (``last_agent_message``): it renders as one collapsible block under the
    title row, collapsed by default. The branch shows the message as
    flowing long-form text — every line indented to the card body column
    with a gray secondary tone (``SECONDARY_TEXT_STYLE``) that matches the
    step-completed footer line, distinct from the foreground title summary
    — with no per-line tree gutter or circle markers, since the message is
    a complete agent turn rather than a list of activity rows. Clicking
    the card title (the displayed cognition report content) or the
    expanded branch body (the agent message itself) toggles the branch
    between collapsed and expanded, so a very long agent message
    collapses with one click; the title-row chevron (``▶`` collapsed,
    ``▼`` expanded) reflects the state.
    """

    ALLOW_SELECT = True

    DEFAULT_CSS = """
    CognitionReasonMessage {
        height: auto;
        padding: 0 1;
        margin: 0 0 1 0;
        background: transparent;
    }

    CognitionReasonMessage .cognition-plan-row {
        height: auto;
        width: 1fr;
    }

    CognitionReasonMessage .cognition-plan-dot {
        width: auto;
        height: auto;
        padding: 0;
        margin: 0;
    }

    CognitionReasonMessage .cognition-plan-header {
        height: auto;
        margin: 0;
        color: $foreground;
        padding: 0;
        width: 1fr;
    }

    CognitionReasonMessage .cognition-plan-chevron {
        height: auto;
        margin: 0;
        padding: 0;
        width: auto;
    }

    CognitionReasonMessage .cognition-plan-branch {
        height: auto;
        margin: 0;
        padding: 0;
        width: 1fr;
    }
    """

    def __init__(
        self,
        *,
        status: str,
        iteration: int,
        plan_action: str = "new",
        assessment_reasoning: str = "",
        plan_reasoning: str = "",
        last_agent_message: str = "",
        **kwargs: Any,
    ) -> None:
        """Initialize a plan-reason card.

        Args:
        status: Plan status (continue, replan, done).
        iteration: Agent-loop iteration index.
        plan_action: `keep` or `new` (internal execution strategy, not displayed).
        assessment_reasoning: Phase-1 status justification from plan-assess.
        plan_reasoning: Optional strategy/summary line (e.g. step completion).
        last_agent_message: Step-completion cards: the step's final assistant
            text (ledger AI content), rendered as a collapsible branch.
        **kwargs: Passed to `Vertical`.
        """
        super().__init__(**kwargs)
        self._status = status
        self._iteration = iteration
        self._plan_action = plan_action if plan_action in ("keep", "new") else ""
        self._assessment_reasoning = assessment_reasoning.strip()
        # Step-completion cards carry the step failure text here, which may
        # embed a traceback — condense so no frame reaches the Markdown body.
        self._plan_reasoning = condense_error_text(plan_reasoning).strip()
        self._last_agent_message = last_agent_message.strip()
        # Branch starts collapsed; only cards that carry a last agent message
        # are collapsible (the chevron and click toggle stay inert otherwise).
        self._branch_expanded = False
        # Cached markdown theme parts (entry, colors, code_theme) — resolved
        # once on first markdown render and reused for the widget's lifetime.
        self._cached_theme_parts: tuple[Any, Any, str] | None = None
        self._dot_widget: Static | None = None
        self._body_widget: _ReasonMarkdownBody | None = None
        self._chevron_widget: _ReasonChevron | None = None
        self._branch_widget: _ReasonBranchBody | None = None

    def _plan_body_text(self) -> str:
        """Assemble the plan body text from assessment and plan reasoning."""
        parts: list[str] = []
        if self._assessment_reasoning:
            parts.append(self._assessment_reasoning)
        if self._plan_reasoning:
            parts.append(self._plan_reasoning)
        if len(parts) == 2:
            first = parts[0]
            if not first.endswith((".", "!", "?")):
                first = f"{first}."
            return f"{first} {parts[1]}"
        if parts:
            return parts[0]
        return ""

    def _branch_collapsible(self) -> bool:
        """True when the card carries a last agent message to expand."""
        return bool(self._last_agent_message)

    def _branch_chevron(self) -> str:
        """Title-row chevron marking the branch state: `▶` collapsed, `▼` expanded.

        Empty when the card has no branch — the same predicate the click
        handler uses, so the marker never advertises a toggle that does
        nothing.
        """
        if not self._branch_collapsible():
            return ""
        g = get_glyphs()
        return g.collapse if self._branch_expanded else g.expand

    def _plan_header_content(self) -> Content:
        """Build the header Content (prefix glyph + plain body).

        Kept for backward compatibility with tests that inspect the header
        content directly. The live widget renders the body as Markdown in
        :meth:`_render_body`; this method returns the plain-text equivalent.
        """
        body = self._plan_body_text()
        return _assemble_card_header(self, body, status=self._status)

    def _get_theme_parts(self) -> tuple[Any, Any, str]:
        """Resolve and cache markdown theme parts for repeated renders."""
        if self._cached_theme_parts is None:
            self._cached_theme_parts = resolve_markdown_theme_parts(self)
        return self._cached_theme_parts

    def _render_body(self) -> Any:
        """Render the plan body as themed Markdown.

        Falls back to plain styled Content when Markdown construction fails,
        so a parse error never blanks out the card.
        """
        text = self._plan_body_text()
        if not text:
            return Content("")
        try:
            entry, colors, code_theme = self._get_theme_parts()
            return ThemedMarkdownRenderer(
                text,
                entry=entry,
                colors=colors,
                code_theme=code_theme,
            )
        except Exception:  # noqa: BLE001  # Degrade gracefully on parse errors.
            return _assemble_card_header(self, text, status=self._status)

    def _render_branch(self) -> Any:
        """Render the last agent message as one plain multi-line text block.

        The message is a complete agent turn, so it renders as flowing
        long-form text (the same gray secondary tone as before) indented to
        the card body column — no per-line tree gutter and no circle glyph
        markers. Blank lines are preserved so paragraph structure survives.
        One leading blank line separates the message from the title summary
        row above so the two read as distinct blocks.
        """
        text = self._last_agent_message
        if not text:
            return Content("")
        return self._render_branch_plain()

    def _render_branch_plain(self) -> Content:
        """Branch body: plain-space indent per line, gray secondary tone.

        Every line is indented to the card body column (aligned with the
        right side of the card prefix dot, via :func:`_card_item_indent`)
        and styled with the muted gray tone used by the step-completed
        footer line, so the expanded content reads as one continuous
        secondary text block, distinct from the foreground title summary.
        A leading blank line separates the branch from the title row.
        """
        indent = _card_item_indent()
        parts: list[object] = [Content.styled("", theme.SECONDARY_TEXT_STYLE)]
        for ln in self._last_agent_message.splitlines():
            parts.append("\n")
            parts.append(Content.styled(f"{indent}{ln}", theme.SECONDARY_TEXT_STYLE))
        return Content.assemble(*parts) if len(parts) > 1 else Content("")

    def _refresh_dot(self) -> None:
        if self._dot_widget is None:
            return
        self._dot_widget.update(_card_dot_prefix_content(self, self._status))

    def _refresh_chevron(self) -> None:
        """Repaint the title-row chevron to match the branch state."""
        if self._chevron_widget is None:
            return
        chevron = self._branch_chevron()
        if not chevron:
            self._chevron_widget.display = False
            return
        self._chevron_widget.display = True
        self._chevron_widget.update(Content.styled(chevron, theme.SECONDARY_TEXT_STYLE))

    def _refresh_branch_visibility(self) -> None:
        """Apply the branch expand/collapse state to the widget tree."""
        if self._branch_widget is None:
            return
        self._branch_widget.display = self._branch_expanded
        if self._branch_expanded:
            self._branch_widget.update(self._render_branch())

    def _click_toggles_branch(self, event: Click) -> bool:
        """Whether a click should toggle the branch: title row or branch body.

        The header `Static` spans the full content width; clicks that land on
        the card container itself (the 1-column padding gutter) still count
        when they fall within the header row's screen region. Clicks on the
        expanded branch body also toggle, so a very long agent message
        collapses with one click instead of scrolling back to the title row.
        """
        header = self._body_widget
        if header is None:
            return False
        if event.widget is header:
            return True
        if event.widget is self._branch_widget:
            return True
        return event.widget is self and header.region.contains_point(
            (event.screen_x, event.screen_y)
        )

    def on_click(self, event: Click) -> None:  # noqa: ARG002
        """Toggle the branch — clicks on the title row or branch body trigger it."""
        if not self._branch_collapsible():
            return
        if not self._click_toggles_branch(event):
            return
        event.stop()
        if screen_has_text_selection(self.screen):
            return
        self.toggle_branch()

    def toggle_branch(self) -> None:
        """Toggle the last-agent-message branch between collapsed and expanded."""
        if not self._branch_collapsible():
            return
        self._branch_expanded = not self._branch_expanded
        # The title row carries the chevron — repaint it first so the marker
        # never lags the branch visibility change.
        self._refresh_chevron()
        self._refresh_branch_visibility()

    def on_mount(self) -> None:
        """Wire child widget references and render initial content."""
        self._dot_widget = self.query_one("#cognition-plan-dot", Static)
        self._body_widget = self.query_one("#cognition-plan-header", _ReasonMarkdownBody)
        self._chevron_widget = self.query_one("#cognition-plan-chevron", _ReasonChevron)
        self._branch_widget = self.query_one("#cognition-plan-branch", _ReasonBranchBody)
        self._refresh_dot()
        if self._body_widget is not None:
            self._body_widget.update(self._render_body())
        self._refresh_chevron()
        self._refresh_branch_visibility()

    def compose(self) -> ComposeResult:
        """Compose prefix glyph, markdown body, chevron, and branch rows."""
        with Horizontal(classes="cognition-plan-row"):
            yield Static("", classes="cognition-plan-dot", id="cognition-plan-dot")
            yield _ReasonMarkdownBody(
                "", markup=False, classes="cognition-plan-header", id="cognition-plan-header"
            )
            yield _ReasonChevron(
                "", markup=False, classes="cognition-plan-chevron", id="cognition-plan-chevron"
            )
        yield _ReasonBranchBody(
            "", markup=False, classes="cognition-plan-branch", id="cognition-plan-branch"
        )
