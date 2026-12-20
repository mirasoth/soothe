"""Map runtime transcript models to Textual widgets (TUI-only)."""

from __future__ import annotations

import json
import logging
import uuid
from typing import TYPE_CHECKING, Any

from soothe_client.display.transcript_types import MessageData, MessageType

from soothe_cli.display.step_phases import PAUSED_STEP_PHASE
from soothe_cli.tui.hitl_vocabulary import (
    APPROVE_LABEL,
    APPROVE_REMEMBER_LABEL,
    ORIGIN_PLAN_MODE_REVIEW,
    ORIGIN_TOOL_APPROVAL,
    REFINE_LABEL,
    REJECT_LABEL,
)

if TYPE_CHECKING:
    from textual.widget import Widget

logger = logging.getLogger(__name__)


def is_restorable_message_data(data: MessageData) -> bool:
    """Return False for message types that must not be mounted from the store."""
    return data.type != MessageType.TOOL


def message_to_widget(data: MessageData) -> Widget:
    """Recreate a widget from this message data.

    Returns:
    The appropriate message widget for this data.
    """
    # Import here to avoid circular imports
    from soothe_cli.tui.widgets.messages import (
        REPORT_VARIANT,
        AppMessage,
        AssistantMessage,
        CognitionGoalTreeMessage,
        CognitionReasonMessage,
        CognitionStepMessage,
        DiffMessage,
        ErrorMessage,
        SkillMessage,
        SummarizationMessage,
        UserMessage,
    )
    from soothe_cli.tui.widgets.messages.cognition_step import _DeferredStepComplete

    match data.type:
        case MessageType.USER | MessageType.QUEUED_USER:
            return UserMessage(data.content, id=data.id)

        case MessageType.ASSISTANT:
            return AssistantMessage(
                data.content,
                id=data.id,
                variant=REPORT_VARIANT if data.loop_output_phase == "goal_completion" else None,
            )

        case MessageType.SKILL:
            widget = SkillMessage(
                skill_name=data.skill_name or "unknown",
                description=data.skill_description or "",
                source=data.skill_source or "",
                body=data.skill_body or "",
                id=data.id,
            )
            widget._deferred_expanded = data.skill_expanded
            return widget

        case MessageType.ERROR:
            return ErrorMessage(data.content, id=data.id)

        case MessageType.APP:
            return AppMessage(data.content, id=data.id)

        case MessageType.SUMMARIZATION:
            return SummarizationMessage(data.content, id=data.id)

        case MessageType.DIFF:
            return DiffMessage(
                data.content,
                file_path=data.diff_file_path or "",
                id=data.id,
            )

        case MessageType.STEP_PROGRESS:
            w = CognitionStepMessage(
                step_id=data.step_progress_id or "",
                description=data.step_progress_description or "",
                id=data.id,
            )
            if data.step_tool_calls_json:
                try:
                    raw_rows = json.loads(data.step_tool_calls_json)
                    if isinstance(raw_rows, list) and raw_rows:
                        w.apply_tool_rows_snapshot(raw_rows)
                except json.JSONDecodeError:
                    logger.warning(
                        "Invalid step_tool_calls_json for %s",
                        data.id,
                    )
            phase = data.step_progress_phase or "pending"
            if phase == PAUSED_STEP_PHASE:
                w._deferred_awaiting_clarification = True
            elif phase == "running":
                w._deferred_running = True
            elif phase == "interrupted":
                w._deferred_interrupted = data.step_summary or "Interrupted"
            elif phase in ("success", "error") and data.step_success is not None:
                w._deferred_complete = _DeferredStepComplete(
                    bool(data.step_success),
                    int(data.step_duration_ms or 0),
                    int(data.step_tool_call_count or 0),
                    str(data.step_summary or ""),
                    reason=data.step_reason or "",
                )
            return w

        case MessageType.COGNITION_REASON:
            return CognitionReasonMessage(
                status=data.cognition_plan_status or "",
                iteration=int(data.cognition_plan_iteration or 0),
                plan_action=data.cognition_plan_action or "",
                assessment_reasoning=data.cognition_plan_assessment or "",
                plan_reasoning=data.cognition_plan_strategy or "",
                last_agent_message=data.cognition_plan_last_message or "",
                id=data.id,
            )

        case MessageType.COGNITION_GOAL_TREE:
            snap: dict[str, Any] = {}
            if data.cognition_goal_snapshot_json:
                try:
                    raw = json.loads(data.cognition_goal_snapshot_json)
                    if isinstance(raw, dict):
                        snap = raw
                except json.JSONDecodeError:
                    logger.warning(
                        "Invalid cognition_goal_snapshot_json for %s",
                        data.id,
                    )
            goal = str(snap.get("goal", "")).strip()
            w = CognitionGoalTreeMessage(
                goal=goal or " ",
                id=data.id,
            )
            if snap:
                w._apply_snapshot(snap)
            return w

        case MessageType.PLAN_REVIEW:
            from soothe_cli.tui.widgets.messages.structured_ask_user import (
                StructuredAskUserWidget,
            )

            action = data.plan_review_action or ""
            comments = data.plan_review_comments or ""
            pending = not action.strip()
            origin = data.plan_origin_node or ORIGIN_PLAN_MODE_REVIEW
            is_tool_approval = origin == ORIGIN_TOOL_APPROVAL
            # Host emits only Approve / Approve & remember / Reject for tool
            # approvals and Approve / Reject / Refine for plan review — the
            # "Edit" option was never produced by any host surface.
            options = [
                {"label": APPROVE_LABEL, "description": "Accept and proceed."},
                {"label": REJECT_LABEL, "description": "Reject."},
            ]
            if is_tool_approval:
                options.insert(
                    1, {"label": APPROVE_REMEMBER_LABEL, "description": "Approve and remember."}
                )
            else:
                options.append({"label": REFINE_LABEL, "description": "Request changes."})
            question_spec = {
                "question": "Action for this plan: Approve, Reject, or Refine?"
                if not is_tool_approval
                else "Approve this tool call?",
                "header": "Plan review" if not is_tool_approval else "Tool approval",
                "options": options,
            }
            comment_option_index = next(
                (
                    i
                    for i, opt in enumerate(question_spec["options"])
                    if str(opt.get("label", "")).lower() == REFINE_LABEL.lower()
                ),
                None,
            )
            w = StructuredAskUserWidget(
                step_id=data.id if pending else "",
                questions=[question_spec],
                widget_id=data.id,
                origin_node=origin,
                body_markdown=data.plan_markdown,
                body_path=data.plan_path,
                allow_custom=False,
                comment_option_index=comment_option_index,
                id=data.id,
            )
            if not pending:
                w._submitted = True  # noqa: SLF001
                w._answers = [action, comments] if comments else [action, ""]  # noqa: SLF001
                w.add_class("is-submitted")
            return w

        case _:
            logger.warning(
                "Unknown MessageType %r for message %s, falling back to AppMessage",
                data.type,
                data.id,
            )
            return AppMessage(data.content, id=data.id)


def message_from_widget(widget: Widget) -> MessageData:
    """Create MessageData from an existing widget.

    Args:
    widget: The message widget to serialize.

    Returns:
    MessageData containing all the widget's state.
    """
    # Deferred: prevents import-order issue — both modules live in the
    # widgets package, and messages is re-exported from widgets/__init__.
    from soothe_cli.tui.widgets.messages import (
        REPORT_VARIANT,
        AppMessage,
        AssistantMessage,
        CognitionGoalTreeMessage,
        CognitionReasonMessage,
        CognitionStepMessage,
        DiffMessage,
        ErrorMessage,
        SkillMessage,
        SummarizationMessage,
        UserMessage,
    )
    from soothe_cli.tui.widgets.messages.structured_ask_user import (
        StructuredAskUserWidget,
    )

    widget_id = widget.id or f"msg-{uuid.uuid4().hex[:8]}"

    if isinstance(widget, StructuredAskUserWidget):
        origin = widget._origin_node or ""  # noqa: SLF001
        is_plan_review = origin == ORIGIN_PLAN_MODE_REVIEW
        is_tool_approval = origin == ORIGIN_TOOL_APPROVAL
        is_hitl = is_plan_review or is_tool_approval
        hitl_questions = list(getattr(widget, "_questions", []) or [])  # noqa: SLF001
        multi_tool = is_tool_approval and len(hitl_questions) > 1
        if widget._submitted and widget._answers and is_hitl:  # noqa: SLF001
            if multi_tool:
                # Per-tool history — a single action summary would collapse
                # the batched decisions into one line (and answers[1] is the
                # second tool's decision here, not a comment).
                from soothe_cli.tui.widgets.messages.structured_ask_user import (
                    tool_label_from_header,
                )

                parts = []
                for i, q in enumerate(hitl_questions):
                    header = q.get("header", "") if isinstance(q, dict) else str(q)
                    ans = widget._answers[i] if i < len(widget._answers) else ""  # noqa: SLF001
                    if ans == APPROVE_LABEL:
                        verdict = "approved"
                    elif ans == APPROVE_REMEMBER_LABEL:
                        verdict = "approved (remember)"
                    elif ans == REJECT_LABEL:
                        verdict = "rejected"
                    else:
                        verdict = ans.strip().lower() or "no decision"
                    parts.append(f"{tool_label_from_header(header)} {verdict}")
                content = "Tool actions: " + "; ".join(parts)
                return MessageData(
                    type=MessageType.PLAN_REVIEW,
                    content=content,
                    id=widget_id,
                    plan_review_action=widget._answers[0],  # noqa: SLF001
                    plan_review_comments=None,
                    plan_markdown=widget._body_markdown or None,  # noqa: SLF001
                    plan_path=widget._body_path or None,  # noqa: SLF001
                    plan_origin_node=origin or None,
                )
            action = widget._answers[0] if widget._answers else ""  # noqa: SLF001
            comments = widget._answers[1] if len(widget._answers) > 1 else ""  # noqa: SLF001
            if is_tool_approval:
                if action == REJECT_LABEL:
                    content = "Tool action rejected"
                elif action == APPROVE_REMEMBER_LABEL:
                    content = "Tool action approved (loop grant recorded)"
                else:
                    content = "Tool action approved"
            else:
                if action == REJECT_LABEL:
                    content = "Plan rejected"
                elif action == REFINE_LABEL:
                    content = (
                        f"Plan refinement requested: {comments}"
                        if comments
                        else "Plan refinement requested"
                    )
                else:
                    content = "Plan approved"
            return MessageData(
                type=MessageType.PLAN_REVIEW,
                content=content,
                id=widget_id,
                plan_review_action=action,
                plan_review_comments=comments or None,
                plan_markdown=widget._body_markdown or None,  # noqa: SLF001
                plan_path=widget._body_path or None,  # noqa: SLF001
                plan_origin_node=widget._origin_node or None,  # noqa: SLF001
            )
        # Awaiting state for HITL origins. An empty action marks the card as
        # unanswered; the plan payload rides along so a restored card stays
        # interactive instead of degrading to plain text. Exception: a
        # multi-tool gate has one question per tool, which the single-question
        # restore shape cannot represent — answering a reconstructed card
        # would submit one answer for N tools (the host maps unanswered tools
        # to the fail-safe reject), so it stays non-interactive.
        if is_hitl and not widget._submitted:  # noqa: SLF001
            if is_plan_review:
                content = "Plan review: awaiting Approve / Reject / Refine"
            elif multi_tool:
                content = (
                    f"Tool approval ({len(hitl_questions)} tools): awaiting a decision per tool"
                )
                return MessageData(type=MessageType.APP, content=content, id=widget_id)
            else:
                content = (
                    f"Tool approval: awaiting {APPROVE_LABEL} / "
                    f"{APPROVE_REMEMBER_LABEL} / {REJECT_LABEL}"
                )
            return MessageData(
                type=MessageType.PLAN_REVIEW,
                content=content,
                id=widget_id,
                plan_review_action="",
                plan_markdown=widget._body_markdown or None,  # noqa: SLF001
                plan_path=widget._body_path or None,  # noqa: SLF001
                plan_origin_node=origin or None,
            )
        answers = widget._answers_collected() if widget._submitted else []  # noqa: SLF001
        if widget._submitted and answers:  # noqa: SLF001
            summary = " | ".join(a for a in answers if a)
            content = f"Clarification: {summary}" if summary else "Clarification answered"
        else:
            content = "Clarification: awaiting answer"
        return MessageData(type=MessageType.APP, content=content, id=widget_id)

    if isinstance(widget, CognitionGoalTreeMessage):
        return MessageData(
            type=MessageType.COGNITION_GOAL_TREE,
            content="",
            id=widget_id,
            cognition_goal_snapshot_json=json.dumps(widget.snapshot_dict()),
        )

    if isinstance(widget, CognitionReasonMessage):
        return MessageData(
            type=MessageType.COGNITION_REASON,
            content="",
            id=widget_id,
            cognition_plan_status=widget._status,
            cognition_plan_iteration=widget._iteration,
            cognition_plan_action=widget._plan_action,
            cognition_plan_assessment=widget._assessment_reasoning,
            cognition_plan_strategy=widget._plan_reasoning,
            cognition_plan_last_message=widget._last_agent_message or None,
        )

    if isinstance(widget, CognitionStepMessage):
        phase = widget._status
        if widget._interrupt_message:
            phase = "interrupted"
        elif widget._awaiting_clarification:
            phase = PAUSED_STEP_PHASE
        return MessageData(
            type=MessageType.STEP_PROGRESS,
            content="",
            id=widget_id,
            step_progress_id=widget._step_id,
            step_progress_description=widget._description,
            step_progress_phase=phase,
            step_success=widget._last_success,
            step_duration_ms=widget._last_duration_ms,
            step_tool_call_count=widget._last_tool_call_count,
            step_summary=(
                widget._interrupt_message if widget._interrupt_message else widget._last_summary
            ),
            step_tool_calls_json=json.dumps(widget.snapshot_tool_rows()),
            step_context_pct=widget._context_pct,
            step_reason=widget._completion_reason,
        )

    if isinstance(widget, SkillMessage):
        return MessageData(
            type=MessageType.SKILL,
            content="",
            id=widget_id,
            skill_name=widget._skill_name,
            skill_description=widget._description,
            skill_source=widget._source,
            skill_body=widget._body,
            skill_expanded=widget._expanded,
        )

    if isinstance(widget, UserMessage):
        return MessageData(
            type=MessageType.USER,
            content=widget._content,
            id=widget_id,
        )

    if isinstance(widget, AssistantMessage):
        return MessageData(
            type=MessageType.ASSISTANT,
            content=widget._content,
            id=widget_id,
            is_streaming=widget._streaming_active,
            loop_output_phase=("goal_completion" if REPORT_VARIANT in widget.classes else None),
        )

    if isinstance(widget, ErrorMessage):
        return MessageData(
            type=MessageType.ERROR,
            content=widget._content,
            id=widget_id,
        )

    # Check specialized subclasses before AppMessage so we keep their type
    # when serializing and can restore their specific styling later.
    if isinstance(widget, DiffMessage):
        return MessageData(
            type=MessageType.DIFF,
            content=widget._diff_content,
            id=widget_id,
            diff_file_path=widget._file_path,
        )

    from soothe_cli.tui.widgets.file_change_preview import FileChangePreviewWidget

    if isinstance(widget, FileChangePreviewWidget):
        path = str(widget.data.get("file_path") or widget.data.get("path") or "")
        summary = f"{widget._action_label}: {path}" if path else widget._action_label
        return MessageData(type=MessageType.APP, content=summary or "Change", id=widget_id)

    if isinstance(widget, SummarizationMessage):
        return MessageData(
            type=MessageType.SUMMARIZATION,
            content=str(widget._content),
            id=widget_id,
        )

    if isinstance(widget, AppMessage):
        return MessageData(
            type=MessageType.APP,
            content=str(widget._content),
            id=widget_id,
        )

    logger.warning(
        "Unknown widget type %s (id=%s), storing as APP message",
        type(widget).__name__,
        widget_id,
    )
    return MessageData(
        type=MessageType.APP,
        content=f"[Unknown widget: {type(widget).__name__}]",
        id=widget_id,
    )
