"""Cognition step message widget."""

from __future__ import annotations

import json
import logging
from time import time
from typing import TYPE_CHECKING, Any, NamedTuple

import textual.events as events
from soothe_client.core.events import TOOL_BUDGET_EXHAUSTED
from soothe_client.ux.task_namespace import (
    is_step_level_task_tool_id,
    normalize_step_task_tool_call_id,
    parse_unified_tool_call_id,
)
from textual.containers import Vertical
from textual.content import Content
from textual.events import Click
from textual.widgets import Static

from soothe_cli.display import theme
from soothe_cli.display.card import (
    _assemble_card_header,
    _card_body_gutter,
    _card_prefix_width,
)
from soothe_cli.display.error_text import condense_error_text
from soothe_cli.display.markdown_theme import build_markdown
from soothe_cli.display.preview_limits import (
    STEP_CARD_COMPACT_WIDTH,
    STEP_CARD_FILE_EDIT_PREVIEW_COUNT,
    STEP_CARD_TITLE_MAX_CHARS,
)
from soothe_cli.display.text_preview import preview_line
from soothe_cli.display.tool_display import compact_arg_text, display_width
from soothe_cli.runtime.presentation.duration_format import format_duration_ms
from soothe_cli.settings import get_glyphs
from soothe_cli.tui.anim_clock import AnimationClock, get_anim_clock
from soothe_cli.tui.widgets.clipboard import (
    screen_has_text_selection,
)
from soothe_cli.tui.widgets.messages._helpers import (
    _is_widget_animation_visible,
    _strip_success_exit_line,
    request_deferred_tools_refresh,
)
from soothe_cli.tui.widgets.messages.cognition_step_activity import (
    StepActivityTree,
    StepCardStatusLine,
    StepRowClassifier,
    StepRowIndex,
    branched_prose_body,
    coerce_todos_list,
    compact_step_title_meta,
    finalize_tool_rows_on_step_end,
    format_file_edit_stats_label,
    has_task_activity_body,
    is_write_todos_tool_name,
    latest_preview_rows,
    normalize_todo_items,
    normalized_task_note_key,
    phase_icon,
    stats_title_suffix,
    subagent_task_label,
    task_delegation_dedupe_key,
)
from soothe_cli.tui.widgets.messages.cognition_step_activity import (
    StepToolRow as _StepToolRow,
)

if TYPE_CHECKING:
    from textual.app import ComposeResult

logger = logging.getLogger(__name__)


class _DeferredStepComplete(NamedTuple):
    success: bool
    duration_ms: int
    tool_call_count: int
    summary: str
    retry_attempt: int | None = None
    recovered: bool | None = None
    prior_tool_calls: int | None = None
    prior_duration_ms: int | None = None
    reason: str | None = None


class CognitionStepMessage(Vertical):
    """Agent-loop act step card with activity tree and status footers."""

    ALLOW_SELECT = True

    DEFAULT_CSS = """
    CognitionStepMessage {
        height: auto;
        padding: 0 1;
        margin: 0 0 1 0;
        background: transparent;
    }

    CognitionStepMessage .step-header {
        height: auto;
        margin: 0;
        color: $foreground;
    }

    CognitionStepMessage .step-subagent-notes {
        margin-top: 0;
        color: $text-muted;
        height: auto;
        overflow-x: hidden;
    }

    CognitionStepMessage .step-detail {
        margin-top: 1;
        color: $text-muted;
        height: auto;
        overflow-x: hidden;
    }

    CognitionStepMessage .step-status {
        height: auto;
        color: $text-muted;
    }

    CognitionStepMessage.-collapsed .step-subagent-notes,
    CognitionStepMessage.-collapsed .step-detail {
        display: none;
    }
    """

    def __init__(
        self,
        step_id: str,
        description: str,
        *,
        interaction_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._step_id = step_id
        self._interaction_mode = interaction_mode
        self._description = description.strip()
        self._status = "pending"  # pending | running | success | error
        self._spinner_position = 0
        self._start_time: float | None = None
        self._anim_subscribed: bool = False
        self._anim_clock: AnimationClock | None = None
        self._last_rows_animation_refresh: float = 0.0
        # Throttling for refresh methods
        self._last_header_refresh: float | None = None
        self._tools_refresh_pending = False
        self._status_widget: Static | None = None
        self._header_widget: Static | None = None
        self._detail_widget: Static | None = None
        self._activity_widget: Static | None = None
        self._deferred_complete: _DeferredStepComplete | None = None
        self._deferred_running: bool = False
        self._deferred_awaiting_clarification: bool = False
        self._awaiting_clarification: bool = False
        self._deferred_surface_sync: bool = False
        self._last_success: bool | None = None
        self._last_duration_ms: int = 0
        self._last_tool_call_count: int = 0
        self._last_summary: str = ""
        # In-execution retry / recovery meta (same-thread recovery).
        self._retry_attempt: int = 0
        self._retry_max: int = 0
        self._prior_tool_calls: int = 0
        self._prior_duration_ms: int = 0
        self._recovered: bool = False
        self._last_retry_error: str = ""
        # Completion reason code; `tool_budget_exhausted` when the per-step
        # tool call budget cut the stream short.
        self._completion_reason: str | None = None
        self._input_tokens: int = 0
        self._output_tokens: int = 0
        # Thread context-window usage fraction (0..1) relayed from CoreAgent
        # step lifecycle events; None until first accounted.
        self._context_pct: float | None = None
        self._interrupt_message: str | None = None
        self._deferred_interrupted: str | None = None
        self._rows: list[_StepToolRow] = []
        self._row_index: dict[str, _StepToolRow] = {}
        self._subagent_notes: list[str] = []
        self._subagent_notes_by_task: dict[str, list[str]] = {}
        self._todos: list[dict[str, str]] = []
        self._reasoning_buffer: str = ""
        """Captured thinking-token reasoning forwarded from the LLM provider."""
        self._pending_reasoning_newline: bool = False
        """Set by ``start_new_reasoning_line`` to insert ``\\n`` before the next delta."""
        self._execute_assistant_buffer: str = ""
        self._last_completed_execute_prose: str = ""
        """Execute-step prose frozen when ``set_complete`` runs (TUI dedupe vs goal_completion)."""
        self._card_collapsed: bool = False
        """Whether the entire card body is collapsed (header remains visible)."""
        self._has_clarification_details: bool = False
        """Whether detail panel currently holds clarification Q/A content."""
        self._has_result_preview: bool = False
        """Whether detail panel currently holds a goal_completion result preview."""
        # Intake-only orphan SubAgent card ; empty on normal step cards.
        self._subagent_type: str = ""
        self._subagent_task_idx: int = 0
        self._invocation_id: str = ""

    def _is_orphan_subagent_card(self) -> bool:
        """True when this widget is an intake-only orphan SubAgent card."""
        return bool(str(self._subagent_type or "").strip())

    def _build_row_index(self) -> StepRowIndex:
        """Classify tool rows once for stats, previews, and activity rendering."""
        if self._is_orphan_subagent_card():
            return StepRowClassifier.build_orphan(
                self._rows,
                task_idx=self._subagent_task_idx,
            )
        return StepRowClassifier.build(self._step_id, self._rows)

    @property
    def last_completed_execute_prose(self) -> str:
        """Prose accumulated from `execute_step` for this step when it completed."""
        return self._last_completed_execute_prose

    @property
    def _mode_prefix(self) -> str:
        """Title prefix for ask/plan modes (empty for agent mode)."""
        if self._interaction_mode == "plan":
            return "[Plan] "
        if self._interaction_mode == "ask":
            return "[Ask] "
        return ""

    @property
    def _suppress_execute_prose(self) -> bool:
        """True when the step's execute prose should not render in the detail panel.

        In plan mode, the agent's final message IS the plan document. The plan
        review card (StructuredAskUserWidget with origin ``plan_mode_review``)
        already renders the full plan body (formatted, collapsible). Showing the
        raw plan markdown again on the step card is redundant — especially after a
        refinement, where the old step card would display the *original* plan
        alongside the *refined* plan review card. Suppress the prose so only the
        review card shows the plan content.
        """
        return self._interaction_mode == "plan"

    def set_description(self, description: str) -> None:
        """Update the step title, rendered as a single-line preview."""
        text = (description or "").strip() or "(step)"
        if text == self._description:
            return
        self._description = text
        self._refresh_header_title()

    def record_token_usage(self, input_tokens: int, output_tokens: int) -> None:
        """Accumulate LLM token usage for this step or SubAgent card."""
        if not input_tokens and not output_tokens:
            return
        self._input_tokens += input_tokens
        self._output_tokens += output_tokens
        if self._status in ("running", "pending"):
            self._sync_step_card_surface()

    def set_context_pct(self, pct: float) -> None:
        """Record the step's own context-window usage fraction (0..1).

        Relay of the per-step `context_percentage_consumed` from CoreAgent step
        completion events. Non-positive values are ignored (unknown). The
        running title repaints so the `ctx N%` meta segment stays live.
        """
        if not isinstance(pct, (int, float)) or isinstance(pct, bool):
            return
        value = max(0.0, min(1.0, float(pct)))
        if value <= 0.0:
            return
        self._context_pct = value
        if self._status in ("running", "pending"):
            self._sync_step_card_surface()

    def _token_budget_suffix(self) -> str:
        """Token budget suffix for status lines, e.g. `↑1.2K ↓345`."""
        if not (self._input_tokens or self._output_tokens):
            return ""
        from soothe_cli.runtime.state.session_stats import format_token_count

        parts: list[str] = []
        parts.append(f"↑{format_token_count(self._input_tokens)}")
        parts.append(f"↓{format_token_count(self._output_tokens)}")
        return " · " + " ".join(parts)

    def _total_tokens_suffix(self) -> str:
        """Dot-separated total consumed tokens for completed footers.

        Formats the step's combined input + output token usage as a single
        compact segment (e.g. `` · 12.3K tokens``) so the completed footer
        reads like `7 tools · 12.3K tokens`. Returns ``""`` when no token
        usage was recorded for this step.
        """
        total = max(0, self._input_tokens) + max(0, self._output_tokens)
        if total <= 0:
            return ""
        from soothe_cli.runtime.state.session_stats import format_token_count

        return f" · {format_token_count(total)} tokens"

    def _compact_title_meta_suffix(self) -> str:
        """Live compact meta for the step title while running."""
        if self._status != "running":
            return ""
        from soothe_cli.runtime.state.session_stats import format_token_count

        index = self._build_row_index()
        elapsed_secs: int | None = None
        if self._start_time is not None:
            elapsed_secs = int(time() - self._start_time)
        return compact_step_title_meta(
            elapsed_secs=elapsed_secs,
            tool_count=index.total_tool_count,
            task_count=index.task_delegation_count,
            input_tokens=self._input_tokens,
            output_tokens=self._output_tokens,
            format_token=format_token_count,
            retry_attempt=self._retry_attempt if self._retry_attempt > 0 else 0,
            retry_max=self._retry_max,
            context_pct=self._context_pct,
            compact=self._is_compact_width(),
        )

    def _retry_meta_suffix(self) -> str:
        """Retry/recovery meta appended to the header across card states.

        - running with retries: ` · ↻ retry 2/5` (warning tone)
        - terminal success after retries: ` · recovered · prior 12 tools` (success tone)
        - terminal failure after retries: ` · failed after 6 attempts` (error tone)
        """
        if self._retry_attempt <= 0:
            return ""
        prior = ""
        if self._prior_tool_calls > 0:
            prior = f" · prior {self._prior_tool_calls} tools"
        if self._status == "running":
            retry_max = self._retry_max if self._retry_max else "?"
            return f" · ↻ retry {self._retry_attempt}/{retry_max}"
        if self._status == "success":
            return f" · recovered{prior}" if self._recovered or prior else ""
        # Terminal failure after retries.
        return f" · failed after {self._retry_attempt} attempts"

    def _retry_meta_tone(self) -> str:
        """Theme tone for the header retry meta segment."""
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001  Unmounted widget (tests / no Textual app)
            colors = theme.DARK_COLORS
        if self._status == "running":
            return colors.warning
        if self._status == "success":
            return colors.success
        return colors.card_error

    @property
    def _tool_budget_exhausted(self) -> bool:
        """True when the step completed via the tool-budget cut."""
        return self._completion_reason == TOOL_BUDGET_EXHAUSTED

    def _budget_exhausted_badge(self) -> str:
        """Header badge text for the tool-budget-exhausted completion."""
        return " · ⚠ tool budget exhausted"

    def set_retry(
        self,
        attempt: int,
        max_attempts: int,
        *,
        prior_tool_calls: int = 0,
        prior_duration_ms: int = 0,
        error_preview: str = "",
        next_backoff_ms: int = 0,
    ) -> None:
        """Record an in-execution retry for this step (same-thread recovery).

        The card stays `running`; the header gains a warning-toned
        `↻ retry N/M` segment and the footer shows what failed and the
        accumulated prior-attempt stats while the executor backs off.
        """
        self._retry_attempt = max(self._retry_attempt, int(attempt))
        if int(max_attempts) > 0:
            self._retry_max = int(max_attempts)
        self._prior_tool_calls = max(self._prior_tool_calls, int(prior_tool_calls))
        self._prior_duration_ms = max(self._prior_duration_ms, int(prior_duration_ms))
        if error_preview.strip():
            self._last_retry_error = condense_error_text(error_preview)
        self._refresh_header_title()
        self._show_retry_status_line(next_backoff_ms)

    def _show_retry_status_line(self, next_backoff_ms: int) -> None:
        """Paint the warning-toned retry footer while backing off."""
        if self._status_widget is None:
            return
        gutter = self._step_goal_tree_gutter()
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001
            colors = theme.DARK_COLORS
        head_bits = [f"↻ retry {self._retry_attempt}/{self._retry_max or '?'}"]
        if self._prior_tool_calls > 0 or self._prior_duration_ms > 0:
            dur_str = format_duration_ms(self._prior_duration_ms)
            prior_bits: list[str] = []
            if self._prior_tool_calls > 0:
                prior_bits.append(f"{self._prior_tool_calls} tools")
            if self._prior_duration_ms > 0:
                prior_bits.append(dur_str)
            head_bits.append(f"prior {', '.join(prior_bits)}")
        head = " · ".join(head_bits)
        suffix = ""
        if self._last_retry_error:
            suffix = f" · {self._last_retry_error[:120]}"
        if next_backoff_ms > 0:
            suffix += f" · retrying in {max(1, next_backoff_ms // 1000)}s"
        self._status_widget.update(
            StepCardStatusLine.footer_retry(
                gutter=gutter,
                icon="↻",
                head=head,
                suffix=suffix,
                colors=colors,
            )
        )
        self._status_widget.display = True

    def _step_title_body(self, meta: str, *, extra_reserve: int = 0) -> str:
        """Fit the step description to one terminal row without losing the stored text."""
        prefix = self._mode_prefix
        text = f"{prefix}{self._description}" if prefix else self._description
        width = self._available_line_width()
        if width is None:
            return preview_line(text, max_chars=STEP_CARD_TITLE_MAX_CHARS)
        return preview_line(
            text,
            max_cols=width,
            reserved_cols=_card_prefix_width() + display_width(meta) + extra_reserve,
        )

    def _step_collapse_chevron(self) -> str:
        """Title-row chevron marking the card body state: `▶` collapsed, `▼` expanded.

        Empty when the card is not collapsible — the same predicate the click
        handler uses, so the marker never advertises a toggle that does
        nothing.
        """
        collapsible = self._status in ("success", "error") or bool(
            self._has_task_activity_body() or self._execute_assistant_buffer.strip()
        )
        if not collapsible:
            return ""
        g = get_glyphs()
        return g.expand if self._card_collapsed else g.collapse

    def _step_header_content(self) -> Content:
        orphan = self._is_orphan_subagent_card()
        base_meta = self._compact_title_meta_suffix()
        retry_meta = self._retry_meta_suffix()
        budget_badge = self._budget_exhausted_badge() if self._tool_budget_exhausted else ""
        meta = f"{base_meta}{retry_meta}{budget_badge}"
        chevron = self._step_collapse_chevron()
        chevron_reserve = display_width(f" {chevron}") if chevron else 0
        body = (
            subagent_task_label(self._subagent_type, self._description)
            if orphan
            else self._step_title_body(meta, extra_reserve=chevron_reserve)
        )
        header = _assemble_card_header(
            self,
            body,
            status=self._status,
            glyph_override=get_glyphs().subagent_prefix if orphan else None,
            spinner_position=self._spinner_position,
            animate_running=self._status == "running",
        )
        tail = Content.styled(f" {chevron}", theme.SECONDARY_TEXT_STYLE) if chevron else None
        if not meta:
            if tail is None:
                return header
            return Content.assemble(header, tail)
        # The retry segment keeps its own tone (warning while retrying,
        # success once recovered, error when the budget is exhausted).
        segments: list[object] = [header]
        if base_meta:
            segments.append(Content.styled(base_meta, theme.SECONDARY_TEXT_STYLE))
        if retry_meta:
            segments.append(Content.styled(retry_meta, self._retry_meta_tone()))
        if budget_badge:
            segments.append(Content.styled(budget_badge, self._retry_meta_tone()))
        if tail is not None:
            segments.append(tail)
        return Content.assemble(*segments)

    def compose(self) -> ComposeResult:
        yield Static(
            self._step_header_content(),
            classes="step-header",
            id="step-cognition-header",
        )
        yield Static(
            "",
            markup=False,
            classes="step-subagent-notes",
            id="step-cognition-subagent-notes",
        )
        yield Static("", classes="step-detail", id="step-cognition-detail", markup=False)
        yield Static("", classes="step-status", id="step-cognition-status", markup=False)

    def _flush_deferred_state_on_mount(self) -> None:
        """Apply deferred lifecycle state in a stable order after mount."""
        if self._deferred_awaiting_clarification:
            self._deferred_awaiting_clarification = False
            self.set_awaiting_clarification()
            return
        if self._deferred_interrupted is not None:
            msg = self._deferred_interrupted
            self._deferred_interrupted = None
            self.set_interrupted(msg)
            return
        if self._deferred_complete is not None:
            deferred = self._deferred_complete
            self._deferred_complete = None
            self.set_complete(
                deferred.success,
                deferred.duration_ms,
                deferred.tool_call_count,
                deferred.summary,
                retry_attempt=deferred.retry_attempt,
                recovered=deferred.recovered,
                prior_tool_calls=deferred.prior_tool_calls,
                prior_duration_ms=deferred.prior_duration_ms,
                reason=deferred.reason or "",
            )
            return
        if self._deferred_running:
            self._deferred_running = False
            self.set_running()
            return
        if self._deferred_surface_sync:
            self._deferred_surface_sync = False
            self._sync_step_card_surface()
            return
        if self._status == "running":
            self._ensure_running_ui()
        elif self._status == "pending":
            self._sync_step_card_surface()

    def on_mount(self) -> None:
        self._header_widget = self.query_one("#step-cognition-header", Static)
        self._status_widget = self.query_one("#step-cognition-status", Static)
        self._detail_widget = self.query_one("#step-cognition-detail", Static)
        self._activity_widget = self.query_one("#step-cognition-subagent-notes", Static)
        self._activity_widget.display = False
        self._status_widget.display = False
        self._detail_widget.display = False
        self._refresh_header_title()
        if self._execute_assistant_buffer.strip() and self._status == "running":
            self._refresh_execute_assistant_running_display()
        self._flush_deferred_state_on_mount()

    def on_resize(self, event: events.Resize) -> None:  # noqa: ARG002
        """Re-truncate the title and tool activity lines when the width changes.

        Both are width-dependent, so a resize repaints the header and the
        activity panel to avoid wrapping. The activity repaint is skipped when
        the card is off-screen (the next visibility-bound surface sync
        re-renders it) and throttled by the standard refresh guard.
        """
        if not getattr(self, "is_mounted", False):
            return
        self._refresh_header_title()
        if not _is_widget_animation_visible(self):
            return
        self._sync_step_card_surface()

    def _click_is_on_title_row(self, event: Click) -> bool:
        """Whether a click should toggle collapse: only the title row counts.

        The header `Static` spans the full content width; clicks that land on
        the card container itself (the 1-column padding gutter) still count
        when they fall within the header row's screen region. Clicks on body
        sections (activity, detail) or the status footer never toggle.
        """
        header = self._header_widget
        if header is None:
            return False
        if event.widget is header:
            return True
        return event.widget is self and header.region.contains_point(
            (event.screen_x, event.screen_y)
        )

    def on_click(self, event: Click) -> None:  # noqa: ARG002
        """Toggle card collapse — only clicks on the title row trigger it."""
        if not self._click_is_on_title_row(event):
            return
        event.stop()
        if screen_has_text_selection(self.screen):
            return
        # If the whole card body is collapsed, always expand it first so one
        # click reliably reveals details (e.g. clarification Q/A content).
        if self._card_collapsed:
            self.toggle_collapse()
            return
        # Terminal cards: click collapses the card back to title + status.
        if self._status in ("success", "error"):
            self.toggle_collapse()
            return
        has_collapsible_content = (
            self._has_task_activity_body() or self._execute_assistant_buffer.strip()
        )
        if has_collapsible_content:
            self.toggle_collapse()

    def toggle_collapse(self) -> None:
        """Toggle the entire card body collapse state."""
        self._card_collapsed = not self._card_collapsed
        self._refresh_collapse_state()

    def _refresh_collapse_state(self) -> None:
        """Update CSS classes and body visibility when collapse state toggles.

        When collapsed, only the header (title) and status footer remain
        visible — all body sections (tools, activity tree, detail) are hidden
        via inline `display = False`. CSS `display: none` alone is
        insufficient because Textual's inline styles take priority over
        cascade rules, so a prior `display = True` set during running would
        keep body widgets visible.

        When expanded, the surface is re-synced to re-show body widgets that
        have content, and detail content (execute prose, clarification Q&A,
        result preview, or error text) is rendered along with the full footer.
        """
        # The title row carries the collapse chevron — repaint it first so the
        # marker never lags the body visibility change.
        self._refresh_header_title()
        if self._card_collapsed:
            self.add_class("-collapsed")
            # Hide ALL body widgets via inline style.  CSS display:none on the
            # -collapsed class cannot override an inline display=True that was
            # set during the running phase (e.g. by _sync_step_card_surface).
            for w in (
                self._activity_widget,
                self._detail_widget,
            ):
                if w is not None:
                    w.display = False
        else:
            self.remove_class("-collapsed")
            # Re-sync surface so body widgets with content become visible again.
            self._sync_step_card_surface()
        if self._status not in ("success", "error"):
            return
        if self._detail_widget is None:
            return
        dur_str = format_duration_ms(self._last_duration_ms)
        tool_part = self._status_tool_stats_suffix(self._last_tool_call_count)
        token_suffix = self._total_tokens_suffix()
        if self._card_collapsed:
            # Body widgets already hidden above; just update the footer.
            if self._interrupt_message:
                return  # Preserve interrupt message already in status widget.
            if self._last_success:
                self._update_step_footer_status_line(
                    f"Completed ({dur_str})",
                    success=True,
                    suffix=f"{tool_part}{token_suffix}",
                )
            else:
                self._update_step_footer_status_line(
                    f"Failed · {dur_str}",
                    success=False,
                    suffix=self._failure_reason_suffix(),
                )
            return
        # Expanded: render detail content and full footer.
        if self._interrupt_message:
            # The status footer already carries the full interrupt label
            # (wording + stats). Rendering it again in the detail body would
            # duplicate the line, so keep the body clear when expanded.
            self._detail_widget.update("")
            self._detail_widget.display = False
            return
        if self._last_success:
            self._update_step_footer_status_line(
                f"Completed ({dur_str})",
                success=True,
                suffix=f"{tool_part}{token_suffix}",
            )
            prose = (self._last_completed_execute_prose or "").strip()
            if prose and not self._suppress_execute_prose:
                self._detail_widget.update(self._step_markdown_execute_body(prose))
                self._detail_widget.display = True
            elif self._has_clarification_details:
                self._detail_widget.display = True
            elif self._has_result_preview:
                self._detail_widget.display = True
            else:
                self._detail_widget.display = False
        else:
            err_text = self._last_summary.strip() or "Step failed"
            self._update_step_footer_status_line(
                f"Failed · {dur_str}",
                success=False,
                suffix=self._failure_reason_suffix(),
            )
            self._detail_widget.update(self._step_branched_error_detail(err_text))
            self._detail_widget.display = True

    def append_execute_assistant_delta(self, delta: str) -> None:
        """Accumulate per-step LoopAIMessage (`phase=execute_step`) prose into this card."""
        if not delta:
            return
        self._execute_assistant_buffer += delta
        if self._status == "running":
            self._refresh_execute_assistant_running_display()

    def start_new_reasoning_line(self) -> None:
        """Mark that the next reasoning delta starts a new LLM call's output.

        Called when the TUI receives a ``soothe.cognition.llm.call.boundary``
        event. The next ``append_reasoning_delta`` will prepend ``\\n`` so
        reasoning from different LLM calls within a step appears on separate
        lines in the thinking pane.
        """
        self._pending_reasoning_newline = True

    def append_reasoning_delta(self, delta: str) -> None:
        """Accumulate captured thinking-token reasoning for the Reasoning branch."""
        if not delta:
            return
        if self._pending_reasoning_newline and self._reasoning_buffer:
            self._reasoning_buffer += "\n"
        self._pending_reasoning_newline = False
        self._reasoning_buffer += delta
        if self._status in ("running", "pending"):
            self._sync_step_card_surface()

    def _refresh_execute_assistant_running_display(self) -> None:
        body = self._execute_assistant_buffer.strip()
        if not body or self._detail_widget is None:
            return
        self._detail_widget.update(self._step_branched_execute_body(body, muted=True))
        self._detail_widget.display = True

    def _has_task_activity_body(self) -> bool:
        """True when the step card should show the task-activity tree panel."""
        index = self._build_row_index()
        return has_task_activity_body(
            index, self._subagent_notes, self._subagent_notes_by_task, self._todos
        ) or bool(self._reasoning_buffer.strip())

    @staticmethod
    def _latest_preview_rows(
        rows: list[_StepToolRow],
        limit: int | None = None,
    ) -> list[_StepToolRow]:
        """Return the most recently appended rows, capped at `limit`."""
        if limit is None:
            return latest_preview_rows(rows)
        return latest_preview_rows(rows, limit)

    def _main_agent_tool_rows_for_preview(self) -> list[_StepToolRow]:
        """Direct main-agent tool rows (excludes task delegations and subgraph tools)."""
        return self._build_row_index().main_tools

    def _task_delegation_dedupe_key(self, row: _StepToolRow) -> str:
        """Stable key for one main-graph task delegation (aliases share one branch)."""
        return task_delegation_dedupe_key(row, self._step_id)

    def _iter_task_delegation_rows(self) -> list[_StepToolRow]:
        """Task delegation rows on this step (unified `{step}:s:task:…` ids)."""
        return self._build_row_index().task_delegations

    def _phase_icon(self, phase: str, g: Any, *, animate_running: bool = False) -> str:
        """Lifecycle glyph for a task branch or tool row."""
        return phase_icon(
            phase,
            g,
            spinner_position=self._spinner_position,
            animate_running=animate_running,
        )

    def _normalized_task_note_key(self, task_tool_call_id: str) -> str:
        return normalized_task_note_key(self._step_id, task_tool_call_id)

    def set_todos(self, todos: list[Any] | None) -> None:
        """Replace CoreAgent todo list shown under the Todo section."""
        if self._apply_todos_payload(todos):
            self._sync_step_card_surface()

    def _apply_todos_payload(self, todos: object) -> bool:
        """Normalize and store todos. Returns True when the list changed.

        Empty payloads are ignored so short-circuited empty `write_todos` does
        not clear a previously shown list.
        """
        if not isinstance(todos, list):
            return False
        normalized = normalize_todo_items(todos)
        if not normalized or normalized == self._todos:
            return False
        self._todos = normalized
        return True

    def _maybe_apply_write_todos_args(self, tool_name: str, args: dict[str, Any] | None) -> bool:
        """Derive Todo section from `write_todos` tool args (daemon has no todo emit)."""
        if not is_write_todos_tool_name(tool_name):
            return False
        payload = args if isinstance(args, dict) else {}
        todos = coerce_todos_list(payload.get("todos"))
        if todos is None:
            raw = payload.get("_raw")
            if isinstance(raw, str) and raw.strip():
                try:
                    loaded = json.loads(raw)
                except (TypeError, ValueError):
                    loaded = None
                if isinstance(loaded, dict):
                    todos = coerce_todos_list(loaded.get("todos"))
                elif isinstance(loaded, list):
                    todos = loaded
        return self._apply_todos_payload(todos)

    def _available_line_width(self) -> int | None:
        """Terminal columns available for one step-card line, or `None` if unknown.

        `Widget.size` is the content area, so only a 2 column safety slack is
        reserved to keep tool activity lines truncating instead of wrapping. The
        terminal fallback also subtracts the card's horizontal padding
        (`padding: 0 1` → 2 columns). Falls back through the app size, then the
        terminal, then `None` (preserves prior fixed-cap behavior for unmounted
        widgets and tests).
        """
        width = 0
        try:
            width = self.size.width
        except Exception:  # noqa: BLE001  # Not mounted / no app
            width = 0
        if width <= 0:
            try:
                size = getattr(self.app, "size", None)
                width = getattr(size, "width", 0) or 0
            except Exception:  # noqa: BLE001  # No active app (tests / unmounted)
                width = 0
        if width <= 0:
            try:
                import shutil

                cols = shutil.get_terminal_size().columns
                return max(0, cols - 4) or None
            except Exception:  # noqa: BLE001
                return None
        return max(0, width - 2)

    def _is_compact_width(self) -> bool:
        """True when the card's line budget is narrower than the compact threshold."""
        width = self._available_line_width()
        return width is not None and 0 < width < STEP_CARD_COMPACT_WIDTH

    def _step_task_activity_content(self) -> Content:
        """Reasoning, To-do, and Tool-use (task markers, tool preview, notes) under the step title."""
        g = get_glyphs()
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001
            colors = theme.DARK_COLORS
        index = self._build_row_index()
        return StepActivityTree.render(
            step_id=self._step_id,
            step_status=self._status,
            index=index,
            subagent_notes=self._subagent_notes,
            subagent_notes_by_task=self._subagent_notes_by_task,
            spinner_position=self._spinner_position,
            colors=colors,
            g=g,
            todos=self._todos,
            reasoning=self._reasoning_buffer,
            max_cols=self._available_line_width(),
            glyph_override=self._step_header_glyph() if self._is_orphan_subagent_card() else None,
            file_edit_preview_limit=STEP_CARD_FILE_EDIT_PREVIEW_COUNT,
        )

    def _sync_step_card_surface(self) -> None:
        """Repaint activity panel, footer status, optional tools list, and timer."""
        mounted = getattr(self, "is_mounted", False)
        has_cached_widgets = self._status_widget is not None or self._activity_widget is not None
        if not mounted and not has_cached_widgets:
            self._deferred_surface_sync = True
            return
        self._deferred_surface_sync = False
        index = self._build_row_index()
        activity_widget = self._activity_widget
        if activity_widget is None:
            try:
                activity_widget = self.query_one("#step-cognition-subagent-notes", Static)
                self._activity_widget = activity_widget
            except Exception:  # noqa: BLE001
                activity_widget = None
        if activity_widget is not None:
            show = has_task_activity_body(
                index, self._subagent_notes, self._subagent_notes_by_task, self._todos
            ) or bool(self._reasoning_buffer.strip())
            if show and not self._card_collapsed:
                activity_widget.update(self._step_task_activity_content())
                activity_widget.display = True
            else:
                activity_widget.display = False

        if self._status == "running":
            self._sync_running_status_text()
        elif self._status == "pending":
            self._refresh_pending_display(index)

        self._maybe_start_running_timer()

    def append_subagent_activity(
        self,
        line: str,
        *,
        task_tool_call_id: str | None = None,
    ) -> None:
        """Append prose or metadata for a delegated task (optional unified parent id)."""
        text = (line or "").strip()
        if not text:
            return
        task_key = self._normalized_task_note_key(task_tool_call_id or "")
        if task_key:
            self._subagent_notes_by_task.setdefault(task_key, []).append(text)
        else:
            self._subagent_notes.append(text)
        self._sync_step_card_surface()

    def _stats_title_suffix(self) -> str:
        """Step status suffix: total tool count plus task delegation count."""
        return stats_title_suffix(self._build_row_index())

    def _status_tool_stats_suffix(self, fallback_count: int = 0) -> str:
        """Tracked scope-local totals for status lines.

        Step cards use `total_tool_count` (main + subgraph). Intake-only orphan
        SubAgent cards use the same index over their filtered subgraph rows.
        Server `tool_call_count` is only a fallback when no local rows exist.

        File-edit stats (count plus aggregate line deltas) form a separate
        middot segment after the tool/task totals.
        """
        index = self._build_row_index()
        tool_count = index.total_tool_count
        # Server totals can inflate when only task markers exist locally.
        if tool_count == 0 and fallback_count > 0 and index.task_delegation_count == 0:
            tool_count = fallback_count
        parts: list[str] = []
        if tool_count:
            from soothe_cli.tui.widgets.messages.cognition_step_activity import (
                format_tool_count_label,
            )

            parts.append(format_tool_count_label(tool_count, singular="tool", plural="tools"))
        if index.task_delegation_count:
            from soothe_cli.tui.widgets.messages.cognition_step_activity import (
                format_tool_count_label,
            )

            parts.append(
                format_tool_count_label(
                    index.task_delegation_count, singular="task", plural="tasks"
                )
            )
        segments: list[str] = []
        if parts:
            segments.append(", ".join(parts))
        file_label = format_file_edit_stats_label(
            index.file_edit_count, index.file_edit_added, index.file_edit_removed
        )
        if file_label:
            segments.append(file_label)
        if segments:
            return " · " + " · ".join(segments)
        if fallback_count > 0:
            return f" · {fallback_count} tools"
        return ""

    def _failure_reason_suffix(self, text: str | None = None) -> str:
        """Clipped first line of the failure summary for footer display.

        Keeps the reason visible even on collapsed cards where the detail
        body is hidden.

        Args:
        text: Optional override; defaults to the card's last summary.

        Returns:
        `" · <reason>"` or `""` when there is no usable reason text.
        """
        source = text if text is not None else self._last_summary
        first_line = (source or "").strip().splitlines()
        if not first_line or not first_line[0].strip():
            return ""
        reason = preview_line(first_line[0].strip(), max_chars=64)
        if reason.lower() in ("step failed", "interrupted"):
            return ""
        return f" · {reason}"

    def _update_step_footer_status_line(
        self,
        head: str,
        *,
        success: bool,
        suffix: str = "",
    ) -> None:
        """Paint the step card footer status (always the last visible body line).

        Args:
        head: The leading status text (e.g. `"Completed (1.2s)"` or
        `"Failed · 1.2s"`) that gets the prominent success/error tone.
        success: Whether this is a successful completion (dim, like tool
        activity rows) or a failure (violet).
        suffix: Optional stats tail (tool counts, token budget) that keeps
        the subdued cognition tone so it doesn't drown out the head.
        """
        if self._status_widget is None:
            return
        g = get_glyphs()
        gutter = self._step_goal_tree_gutter()
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001
            colors = theme.DARK_COLORS
        icon = g.checkmark if success else g.error
        self._status_widget.update(
            StepCardStatusLine.footer_completed(
                gutter=gutter,
                icon=icon,
                head=head,
                suffix=suffix,
                success=success,
                colors=colors,
            )
        )
        self._status_widget.display = True

    def _refresh_header_title(self) -> None:
        if self._header_widget is None:
            return
        self._header_widget.update(self._step_header_content())

    def _step_header_glyph(self) -> str:
        """Glyph used for this card's header prefix (subagent glyph for orphan cards)."""
        return (
            get_glyphs().subagent_prefix
            if self._is_orphan_subagent_card()
            else get_glyphs().tool_prefix
        )

    def _step_goal_tree_gutter(self) -> str:
        """Left column matching :meth:`CognitionGoalTreeMessage._indent_prefix`.

        Pads to the card header prefix width so body lines align to the right
        of the dot space (see :func:`_card_body_gutter`).
        """
        return _card_body_gutter(self._step_header_glyph())

    def _step_branched_execute_body(self, body: str, *, muted: bool = True) -> Content:
        """Streamed execute-phase prose: tree gutter per line."""
        g = get_glyphs()
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001
            colors = theme.DARK_COLORS
        style = colors.muted if muted else colors.success
        return branched_prose_body(
            body,
            gutter=_card_body_gutter(self._step_header_glyph()),
            circle_empty=g.circle_empty,
            style=style,
        )

    def _step_markdown_execute_body(self, body: str) -> Any:
        """Render completed execute-phase prose as themed markdown.

        Mirrors the goal-completion report rendering: the step's final
        prose is parsed as Markdown (headings, lists, code blocks, links)
        via the active markdown theme preset, instead of the plain
        tree-gutter wrapping used during streaming. Falls back to the
        branched-prose rendering when Markdown construction fails.
        """
        text = (body or "").strip()
        if not text:
            return Content("")
        try:
            return build_markdown(text, self)
        except Exception:  # noqa: BLE001  # Degrade gracefully on parse errors.
            logger.debug("step markdown render failed; falling back to prose", exc_info=True)
            return self._step_branched_execute_body(text, muted=True)

    def _step_branched_error_detail(self, err_text: str) -> Content:
        """Multiline error body: first line `⎿ ✗ …`; continuations `⎿ ○ …`.

        Renders verbatim: callers pass the already-condensed summary (see
        `set_complete`), possibly followed by the step's execute prose —
        which must never be re-condensed even if it quotes traceback-shaped
        text, because it is the assistant's authored output, not a payload.
        """
        g = get_glyphs()
        gutter = self._step_goal_tree_gutter()
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001
            colors = theme.DARK_COLORS
        tone = colors.card_error
        mark = g.error
        raw = (err_text or "").strip()
        if not raw:
            return Content("")
        lines = raw.splitlines()
        parts: list[object] = []
        for i, ln in enumerate(lines):
            if i:
                parts.append("\n")
            if i == 0:
                parts.append(Content.styled(f"{gutter}{mark} {ln}", tone))
            else:
                sub = f"{_card_body_gutter(self._step_header_glyph())}{g.circle_empty} "
                parts.append(Content.styled(f"{sub}{ln}", tone))
        return Content.assemble(*parts)

    def request_tools_display_refresh(self, *, immediate: bool = False) -> None:
        """Queue or run a card surface repaint (batched across cards during streaming)."""
        if immediate:
            self._tools_refresh_pending = False
            self._sync_step_card_surface()
            return
        self._tools_refresh_pending = True
        request_deferred_tools_refresh(self)

    def _flush_deferred_tools_refresh(self) -> None:
        if not self._tools_refresh_pending:
            return
        self._tools_refresh_pending = False
        self._sync_step_card_surface()

    def add_tool_call(
        self,
        tool_call_id: str,
        tool_name: str,
        args: dict[str, Any],
        *,
        raw_args: str = "",
        is_task_row: bool = False,
    ) -> None:
        """Register a new tool row (pending).

        Args:
        tool_call_id: Unique tool call identifier.
        tool_name: Tool name for display.
        args: Parsed tool arguments.
        raw_args: Raw JSON args string from streaming (stored on the row for
        later merge when args arrive incrementally).
        is_task_row: Mark as task delegation row (flat marker on step card).
        """
        tcid = str(tool_call_id).strip()
        if not tcid:
            return
        if not is_task_row:
            _, type_code, _, _ = parse_unified_tool_call_id(tcid)
            if is_step_level_task_tool_id(tcid) or (
                (tool_name or "").strip() == "task" and type_code != "t"
            ):
                is_task_row = True
        if is_task_row and is_step_level_task_tool_id(tcid):
            parsed_sid, _, _, _ = parse_unified_tool_call_id(tcid)
            if parsed_sid and parsed_sid != self._step_id:
                is_task_row = False
            else:
                canonical_tcid = normalize_step_task_tool_call_id(self._step_id, tcid)
                for existing_id, existing_row in list(self._row_index.items()):
                    if self._task_delegation_dedupe_key(existing_row) != canonical_tcid:
                        continue
                    if existing_id == canonical_tcid:
                        self.update_tool_args(canonical_tcid, args)
                        return
                    self._migrate_tool_row_id(existing_id, canonical_tcid)
                    self.update_tool_args(canonical_tcid, args)
                    return
                tcid = canonical_tcid
        if tcid in self._row_index:
            self.update_tool_args(tcid, args)
            return
        # Deduplicate task rows by semantic identity before creating.
        # Multiple streaming chunks may arrive with different raw tool_call_ids
        # for the same delegation (same subagent_type + description). Check for
        # existing task row with matching semantics, not just tool_call_id.
        if is_task_row and tool_name == "task":
            candidate_subagent = str(args.get("subagent_type") or "").strip()
            candidate_desc = str(args.get("description") or args.get("prompt") or "").strip()
            candidate_desc_compact = compact_arg_text(candidate_desc)
            for existing_row in self._rows:
                if not getattr(existing_row, "is_task_row", False):
                    continue
                existing_args = existing_row.args or {}
                existing_subagent = str(existing_args.get("subagent_type") or "").strip()
                existing_desc = str(
                    existing_args.get("description") or existing_args.get("prompt") or ""
                ).strip()
                existing_desc_compact = compact_arg_text(existing_desc)
                # Match by subagent_type + description semantics
                if candidate_subagent == existing_subagent:
                    # If both have descriptions, compare compacted form (allows minor diffs)
                    if candidate_desc_compact and existing_desc_compact:
                        if candidate_desc_compact == existing_desc_compact:
                            self.update_tool_args(existing_row.tool_call_id, args)
                            return
                    # If only subagent_type matches and one has no description,
                    # treat as same delegation (streaming may fill description later)
                    elif not candidate_desc_compact or not existing_desc_compact:
                        self.update_tool_args(existing_row.tool_call_id, args)
                        return
        row_args: dict[str, Any] = dict(args or {})
        if not row_args and raw_args:
            # Subgraph rows often arrive before namespace binding with only raw JSON.
            # Parse once so task-branch activity can render arguments immediately.
            try:
                loaded = json.loads(raw_args)
            except (TypeError, ValueError):
                loaded = None
            if isinstance(loaded, dict):
                from soothe_client.display.message_processing import extract_tool_args_dict

                parsed_from_raw = extract_tool_args_dict(loaded)
                if parsed_from_raw:
                    row_args.update(parsed_from_raw)
        if raw_args:
            row_args["_raw"] = raw_args
        row = _StepToolRow(
            tool_call_id=tcid,
            tool_name=(tool_name or "tool").strip() or "tool",
            args=row_args,
            phase="pending",
            is_task_row=is_task_row,
        )
        if not is_task_row:
            _, type_code, _, _ = parse_unified_tool_call_id(tcid)
            if type_code == "t":
                row.phase = "running"
                row.started_at = time()
        self._rows.append(row)
        self._row_index[tcid] = row
        self._maybe_apply_write_todos_args(row.tool_name, row_args)
        self._refresh_header_title()
        self._sync_step_card_surface()

    def promote_to_running_if_pending(self) -> None:
        """Transition `pending` → `running` ( promotion only)."""
        if self._status != "pending":
            return
        if getattr(self, "is_mounted", False):
            self.set_running()
            return
        self._status = "running"
        self._start_time = time()
        self._deferred_running = True

    def _canonical_task_lookup_key(self, tool_call_id: str) -> str | None:
        """Normalized task row key when `tool_call_id` denotes a step-level delegation."""
        tcid = str(tool_call_id).strip()
        if not tcid:
            return None
        if is_step_level_task_tool_id(tcid):
            parsed_sid, _, _, _ = parse_unified_tool_call_id(tcid)
            if parsed_sid and parsed_sid != self._step_id:
                return None
            return normalize_step_task_tool_call_id(self._step_id, tcid)
        return None

    def has_tool_call_row(self, tool_call_id: str) -> bool:
        """Return True if this step card already tracks `tool_call_id` (or its task alias)."""
        tcid = str(tool_call_id).strip()
        if not tcid:
            return False
        if tcid in self._row_index:
            return True
        task_key = self._canonical_task_lookup_key(tcid)
        if not task_key:
            return False
        if task_key in self._row_index:
            return True
        return any(
            self._task_delegation_dedupe_key(row) == task_key for row in self._row_index.values()
        )

    def _migrate_tool_row_id(self, old_id: str, new_id: str) -> None:
        """Rename a tracked tool row (e.g. provider id → unified step task id)."""
        old = str(old_id).strip()
        new = str(new_id).strip()
        if not old or not new or old == new:
            return
        row = self._row_index.pop(old, None)
        if row is None:
            return
        row.tool_call_id = new
        self._row_index[new] = row
        self._rows = [row if r.tool_call_id == old else r for r in self._rows]
        cache = self._row_content_by_id.pop(old, None)
        if cache is not None:
            self._row_content_by_id[new] = cache
        cache_key = self._row_cache_key_by_id.pop(old, None)
        if cache_key is not None:
            self._row_cache_key_by_id[new] = cache_key

    def row_duration_ms_since_started(self, tool_call_id: str) -> int:
        """Elapsed ms since this row entered running state (for result lines)."""
        row = self._row_index.get(str(tool_call_id))
        if row is None or row.started_at is None:
            return 0
        return int((time() - row.started_at) * 1000)

    def update_tool_args(self, tool_call_id: str, args: dict[str, Any]) -> None:
        """Refresh kwargs when streaming fills in arguments."""
        from soothe_client.display.message_processing import extract_tool_args_dict

        from soothe_cli.runtime.parse.tool_call_resolution import tool_args_meaningful

        row = self._row_index.get(str(tool_call_id))
        if row is None:
            return
        incoming = extract_tool_args_dict(args or {})
        merged = dict(row.args or {})
        if incoming:
            merged.update(incoming)
        explicit_args = {
            k: v for k, v in merged.items() if k not in {"_raw", "_subgraph_tool", "value"}
        }
        if explicit_args:
            # Once explicit args arrive, stale placeholder ``_raw`` should not shadow them.
            merged.pop("_raw", None)
        else:
            parsed_from_raw = extract_tool_args_dict({"_raw": merged.get("_raw", "")})
            if parsed_from_raw:
                merged.update(parsed_from_raw)
        if not tool_args_meaningful(merged):
            return
        if merged == row.args:
            return
        row.args = merged
        self._maybe_apply_write_todos_args(row.tool_name, merged)
        self._sync_step_card_surface()

    def set_tool_running(self, tool_call_id: str) -> None:
        """Mark a tool row as executing (after approval)."""
        row = self._row_index.get(str(tool_call_id))
        if row is None or row.phase not in ("pending", "running"):
            return
        row.phase = "running"
        row.started_at = time()
        self._sync_step_card_surface()

    def set_tool_success(self, tool_call_id: str, result: str, *, duration_ms: int = 0) -> None:
        """Finalize a tool row as success."""
        row = self._row_index.get(str(tool_call_id))
        if row is None:
            return
        row.phase = "success"
        row.output = _strip_success_exit_line(result)
        row.duration_ms = duration_ms
        row.started_at = None
        self._sync_step_card_surface()

    def set_tool_error(self, tool_call_id: str, error: str, *, duration_ms: int = 0) -> None:
        """Finalize a tool row as error.

        The error text is condensed on entry so a tool payload carrying a
        traceback never keeps frames in widget state or in the persisted
        snapshot.
        """
        row = self._row_index.get(str(tool_call_id))
        if row is None:
            return
        row.phase = "error"
        row.output = condense_error_text(error)
        row.duration_ms = duration_ms
        row.started_at = None
        self._sync_step_card_surface()

    def set_tool_rejected(self, tool_call_id: str) -> None:
        """Mark a tool row as rejected."""
        row = self._row_index.get(str(tool_call_id))
        if row is None:
            return
        row.phase = "rejected"
        row.started_at = None
        self._sync_step_card_surface()

    def set_tool_skipped(self, tool_call_id: str) -> None:
        """Mark a tool row skipped (batch reject / incomplete)."""
        row = self._row_index.get(str(tool_call_id))
        if row is None:
            return
        row.phase = "skipped"
        row.started_at = None
        self._sync_step_card_surface()

    def mark_unfinished_tools_on_step_complete(self, *, success: bool) -> None:
        """Finalize open tool rows when the step card completes.

        On successful steps, pending/running/skipped tools are marked `success`
        so branches show Done instead of Skipped/Pending when the task finished
        without per-tool ToolMessage events.
        """
        finalize_tool_rows_on_step_end(
            self._rows,
            self._iter_task_delegation_rows(),
            success=success,
        )
        self._sync_step_card_surface()

    def iter_open_tool_calls_for_interrupt(self) -> list[dict[str, Any]]:
        """Tool call dicts for interrupted AIMessage state (non-task rows only)."""
        out: list[dict[str, Any]] = []
        for row in self._rows:
            if row.phase in ("pending", "running"):
                out.append(
                    {
                        "id": row.tool_call_id,
                        "name": row.tool_name,
                        "args": dict(row.args),
                    }
                )
        return out

    def snapshot_tool_rows(self) -> list[dict[str, Any]]:
        """Serialize tool rows for `MessageData`."""
        return [
            {
                "id": r.tool_call_id,
                "name": r.tool_name,
                "args": dict(r.args),
                "phase": r.phase,
                "output": r.output,
                "duration_ms": r.duration_ms,
                "started_at": r.started_at,
                "parent_tool_call_id": r.parent_tool_call_id,
                "is_task_row": r.is_task_row,
            }
            for r in self._rows
        ]

    def apply_tool_rows_snapshot(self, rows: list[dict[str, Any]]) -> None:
        """Restore tool rows from :meth:`snapshot_tool_rows` output."""
        self._rows = []
        self._row_index = {}
        for raw in rows or []:
            tcid = str(raw.get("id", "")).strip()
            if not tcid:
                continue
            name = str(raw.get("name", "tool") or "tool")
            args = raw.get("args")
            if not isinstance(args, dict):
                args = {}
            phase = str(raw.get("phase", "pending"))
            is_task = bool(raw.get("is_task_row")) or is_step_level_task_tool_id(tcid)
            parent = raw.get("parent_tool_call_id")
            parent_id = str(parent).strip() if parent else None
            row = _StepToolRow(
                tool_call_id=tcid,
                tool_name=name,
                args=dict(args),
                phase=phase,
                output=str(raw.get("output", "") or ""),
                duration_ms=int(raw.get("duration_ms", 0) or 0),
                started_at=raw.get("started_at"),
                parent_tool_call_id=parent_id,
                is_task_row=is_task,
            )
            self._rows.append(row)
            self._row_index[tcid] = row
        self._refresh_header_title()
        self._sync_step_card_surface()

    def _sync_running_status_text(self) -> None:
        """Hide the Running footer; live meta lives on the step title."""
        if self._status != "running":
            return
        if self._status_widget is not None:
            self._status_widget.display = False
        self._refresh_header_title()

    def _refresh_pending_display(self, index: StepRowIndex | None = None) -> None:
        """Show waiting state for planned steps that are not executing yet."""
        if self._status != "pending" or self._status_widget is None:
            return
        if index is None:
            index = self._build_row_index()
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001
            colors = theme.DARK_COLORS
        g = get_glyphs()
        gutter = _card_body_gutter(self._step_header_glyph())
        self._status_widget.update(
            StepCardStatusLine.footer_pending(
                gutter=gutter,
                circle_empty=g.circle_empty,
                stats_suffix=stats_title_suffix(index),
                token_suffix=self._token_budget_suffix(),
                colors=colors,
            )
        )
        self._status_widget.display = True

    def _maybe_start_running_timer(self) -> None:
        """Start the spinner timer when the step is running and mounted."""
        if self._status != "running":
            return
        if self._start_time is None:
            self._start_time = time()
        if self._status_widget is not None:
            self._status_widget.display = False
        if not self._anim_subscribed and getattr(self, "is_mounted", False):
            self._anim_clock = get_anim_clock(self.app)
            self._anim_clock.subscribe(self, self._update_running_animation)
            self._anim_subscribed = True

    def _ensure_running_ui(self) -> None:
        """Refresh title meta / activity and start the spinner timer if needed."""
        if self._status != "running":
            return
        self._sync_step_card_surface()

    def set_running(self) -> None:
        """Show animated running state (call after mount)."""
        if self._status == "running":
            self._ensure_running_ui()
            return
        self._status = "running"
        self._awaiting_clarification = False
        self._has_clarification_details = False
        self._start_time = time()
        self._refresh_header_title()
        self._ensure_running_ui()

    def _stop_animation(self) -> None:
        if self._anim_subscribed:
            self._anim_subscribed = False
            if self._anim_clock is not None:
                self._anim_clock.unsubscribe(self)

    def _update_running_animation(self) -> None:
        """Animation timer callback: advance spinner and repaint the card surface."""
        if self._status != "running":
            return
        if not _is_widget_animation_visible(self):
            return
        frames = get_glyphs().spinner_frames
        self._spinner_position = (self._spinner_position + 1) % len(frames)
        self._refresh_header_title()
        self._sync_step_card_surface()

    def _auto_collapse_on_terminal(self) -> None:
        """Collapse card body to title + status when reaching terminal status.

        Called at the end of `set_complete` / `set_interrupted` so the card
        shows only the header (title) and status footer. Clicking expands the
        card to reveal full detail (activity tree, execute prose, error text).
        Does not override a prior manual collapse.
        """
        if self._card_collapsed:
            return
        self._card_collapsed = True
        for w in (
            self._activity_widget,
            self._detail_widget,
        ):
            if w is not None:
                w.display = False
        if getattr(self, "is_mounted", False):
            self.add_class("-collapsed")
        self._refresh_header_title()

    def set_complete(
        self,
        success: bool,
        duration_ms: int,
        tool_call_count: int,
        summary: str,
        *,
        retry_attempt: int | None = None,
        recovered: bool | None = None,
        prior_tool_calls: int | None = None,
        prior_duration_ms: int | None = None,
        reason: str = "",
    ) -> None:
        """Finalize step with duration, tool count, and summary text.

        Optional retry-recovery kwargs carry the prior-attempt stats so the
        header/footer can show `recovered · prior N tools` after a same-thread
        recovery. Traceback-laden summaries are condensed once here so every
        downstream consumer (stored summary, footer reason suffix, error
        detail body) sees the short crash form. A `tool_budget_exhausted`
        reason renders the dedicated budget badge and suppresses the
        truncated execute prose.
        """
        summary = condense_error_text(summary)
        self._stop_animation()
        self._status = "success" if success else "error"
        self._awaiting_clarification = False
        if retry_attempt is not None and int(retry_attempt) > 0:
            self._retry_attempt = int(retry_attempt)
        if recovered is not None:
            self._recovered = bool(recovered)
        if prior_tool_calls is not None:
            self._prior_tool_calls = max(self._prior_tool_calls, int(prior_tool_calls))
        if prior_duration_ms is not None:
            self._prior_duration_ms = max(self._prior_duration_ms, int(prior_duration_ms))
        self._completion_reason = str(reason or "").strip() or None
        self._refresh_header_title()
        self._last_success = success
        self._last_duration_ms = duration_ms
        self._last_tool_call_count = tool_call_count
        self._last_summary = summary.strip()
        if self._status_widget is None or self._detail_widget is None:
            self._deferred_complete = _DeferredStepComplete(
                success,
                duration_ms,
                tool_call_count,
                summary,
                retry_attempt=self._retry_attempt or None,
                recovered=self._recovered or None,
                prior_tool_calls=self._prior_tool_calls or None,
                prior_duration_ms=self._prior_duration_ms or None,
                reason=self._completion_reason,
            )
            return

        self.mark_unfinished_tools_on_step_complete(success=success)

        dur_str = format_duration_ms(duration_ms)
        tool_part = self._status_tool_stats_suffix(tool_call_count)
        token_suffix = self._total_tokens_suffix() if success else self._token_budget_suffix()

        prose = self._execute_assistant_buffer.strip()
        self._last_completed_execute_prose = prose
        self._execute_assistant_buffer = ""

        if success:
            recovery_suffix = ""
            if self._retry_attempt > 1 and self._recovered:
                recovery_suffix = f" · recovered · prior {self._prior_tool_calls} tools"
            budget_suffix = self._budget_exhausted_badge() if self._tool_budget_exhausted else ""
            self._update_step_footer_status_line(
                f"Completed ({dur_str})",
                success=True,
                suffix=f"{tool_part}{token_suffix}{recovery_suffix}{budget_suffix}",
            )
            self._sync_step_card_surface()
            if self._tool_budget_exhausted:
                # The budget cut the stream mid-hop: the buffered prose is a
                # truncated artifact, not a step conclusion. Show the badge
                # instead of rendering the partial text as the step result.
                self._detail_widget.update("")
            elif prose and not self._suppress_execute_prose:
                self._detail_widget.update(self._step_markdown_execute_body(prose))
            elif self._detail_widget is not None:
                # Clear stale running-display content (e.g. plan markdown in
                # plan mode) so the detail panel is empty when collapsed.
                self._detail_widget.update("")
            self._auto_collapse_on_terminal()
            return

        err_text = summary.strip() or "Step failed"
        failed_head = f"Failed · {dur_str}"
        if self._retry_attempt > 1:
            failed_head = f"Failed after {self._retry_attempt} attempts · {dur_str}"
        self._update_step_footer_status_line(
            f"{failed_head}{token_suffix}",
            success=False,
            suffix=self._failure_reason_suffix(summary),
        )
        if prose:
            err_text = f"{err_text}\n\n{prose}"
        self._detail_widget.update(self._step_branched_error_detail(err_text))
        self._sync_step_card_surface()
        self._auto_collapse_on_terminal()

    def set_clarification_details(
        self,
        *,
        questions: list[str],
        answers: list[str],
        source: str,
        confidence: float | None,
    ) -> None:
        """Show a compact answered-notice on the step card.

        Only a status line is shown — the full Q&A pairs render in the
        dedicated clarification/QA card.
        """
        if not questions and not answers:
            return
        self._has_clarification_details = True
        if self._status_widget is not None:
            g = get_glyphs()
            gutter = _card_body_gutter(self._step_header_glyph())
            header_bits = [f"from {source or 'unknown'}"]
            if confidence is not None:
                header_bits.append(f"confidence={confidence:.2f}")
            summary = "Answered (" + ", ".join(header_bits) + ")"
            line = f"{gutter}{g.circle_filled} {summary}"
            try:
                colors = theme.get_theme_colors(self)
            except Exception:  # noqa: BLE001
                colors = theme.DARK_COLORS
            self._status_widget.update(Content.styled(line, colors.success))
            self._status_widget.display = True

    def set_result_preview(self, text: str) -> None:
        """Show a short preview of the goal_completion result in the detail area."""
        if not text.strip():
            return
        self._has_result_preview = True
        lines = text.strip().splitlines()
        preview_lines = lines[:8]
        preview = "\n".join(preview_lines)
        remaining = len(lines) - 8
        if remaining > 0:
            ellipsis = get_glyphs().ellipsis
            preview += f"\n{ellipsis} {remaining} more lines — full report below"
        if self._detail_widget is None:
            return
        g = get_glyphs()
        sub = f"{_card_body_gutter(self._step_header_glyph())}{g.circle_empty} "
        assembled: list[object] = []
        if self._last_success is not None:
            dur_str = format_duration_ms(self._last_duration_ms)
            tool_part = self._status_tool_stats_suffix(self._last_tool_call_count)
            token_suffix = self._total_tokens_suffix()
            self._update_step_footer_status_line(
                f"Completed ({dur_str})",
                success=True,
                suffix=f"{tool_part}{token_suffix}",
            )
        first_pv = True
        for ln in preview.splitlines():
            if not first_pv:
                assembled.append("\n")
            first_pv = False
            assembled.append(Content.styled(f"{sub}{ln}", "dim"))
        self._detail_widget.update(Content.assemble(*assembled))
        if not self._card_collapsed:
            self._detail_widget.display = True

    def set_awaiting_clarification(self) -> None:
        """Pause the animation and show the awaiting-notice on the step card.

        Stops the spinner and marks the card pending; the questions render in
        the dedicated clarification/QA card.
        """
        self._stop_animation()
        self._status = "pending"
        self._awaiting_clarification = True
        self._refresh_header_title()
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001  # Unmounted widget (tests / no Textual app)
            colors = theme.DARK_COLORS
        if self._status_widget is not None:
            g = get_glyphs()
            gutter = _card_body_gutter(self._step_header_glyph())
            line = f"{gutter}{g.circle_empty} Awaiting your answer..."
            self._status_widget.update(Content.styled(line, colors.warning))
            self._status_widget.display = True

    def set_clarification_deferred(self, reason: str) -> None:
        """Show the deferred clarification notice on the step card.

        Stops the spinner and shows an informational status line — the loop
        has terminated, so the user should provide more detail next message.
        """
        self._stop_animation()
        self._status = "pending"
        self._awaiting_clarification = False
        self._refresh_header_title()
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001  # Unmounted widget (tests / no Textual app)
            colors = theme.DARK_COLORS
        if self._status_widget is not None:
            g = get_glyphs()
            gutter = _card_body_gutter(self._step_header_glyph())
            short_reason = reason[:120] + "…" if len(reason) > 120 else reason
            line = f"{gutter}{g.circle_empty} Clarification deferred: {short_reason}"
            self._status_widget.update(Content.styled(line, colors.warning))
            self._status_widget.display = True

    def set_interrupted(self, message: str) -> None:
        """Mark step as aborted (stream error / cancel) while still running.

        The message is condensed so an abort carrying a traceback renders as
        the plain reason instead of a stack dump.
        """
        self._stop_animation()
        self._status = "error"
        self._awaiting_clarification = False
        self._refresh_header_title()
        self._execute_assistant_buffer = ""
        self._last_completed_execute_prose = ""
        self._interrupt_message = condense_error_text(message)
        for row in self._rows:
            if row.phase in ("pending", "running"):
                row.phase = "skipped"
                row.started_at = None
        self._sync_step_card_surface()
        try:
            colors = theme.get_theme_colors(self)
        except Exception:  # noqa: BLE001  # Unmounted widget (tests / no Textual app)
            colors = theme.DARK_COLORS
        if self._status_widget:
            g = get_glyphs()
            gutter = _card_body_gutter(self._step_header_glyph())
            self._status_widget.update(
                Content.styled(f"{gutter}{g.interrupted} {message}", colors.secondary)
            )
            self._status_widget.display = True
        self._auto_collapse_on_terminal()

    def _sync_task_row_status_from_subagent(self, task_key: str, success: bool) -> None:
        """Update task row icon when a delegated task completes.

        Args:
        task_key: Dedupe key or raw task tool_call_id for the delegation row.
        success: True for success (✓ icon), False for error (✗ icon).
        """
        if not task_key:
            return
        # Accept either raw or normalized ids from wire lifecycle events.
        raw = str(task_key).strip()
        candidates = {raw, normalize_step_task_tool_call_id(self._step_id, raw)}
        for row in self._rows:
            if not getattr(row, "is_task_row", False):
                continue
            row_key = task_delegation_dedupe_key(row, self._step_id)
            if row_key in candidates or str(row.tool_call_id).strip() in candidates:
                row.phase = "success" if success else "error"
                row.started_at = None
                self._sync_step_card_surface()
                return


def create_subagent_card(
    step_id: str,
    description: str,
    subagent_type: str,
    *,
    task_idx: int = 0,
    **kwargs: Any,
) -> CognitionStepMessage:
    """Create an intake-only orphan SubAgent card (shared step-card style path).

    In-step `task` delegations stay on the parent step card. This factory only
    sets orphan fields (`_subagent_type`, etc.); header meta, Tool-use / To-do
    activity, and footers use the same `CognitionStepMessage` methods.

    Args:
    step_id: Display step id (synthetic for orphans).
    description: Task description from tool args.
    subagent_type: Subagent type name (e.g., "deep_research", "browser_use").
    task_idx: Task index for filtering subgraph rows (type `t`).
    **kwargs: Additional arguments for CognitionStepMessage.

    Returns:
    CognitionStepMessage configured as an orphan SubAgent card.
    """
    card = CognitionStepMessage(
        step_id=step_id,
        description=description,
        **kwargs,
    )
    card._subagent_type = str(subagent_type or "?").strip() or "?"
    card._subagent_task_idx = task_idx
    card._status = "running"
    card._start_time = time()
    return card
