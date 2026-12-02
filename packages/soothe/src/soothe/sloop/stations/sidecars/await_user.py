"""Loop graph node that resolves a pending clarification."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from soothe.sloop.clarification.gate_kinds import (
    build_requested_payload,
    classify_gate,
    human_attached_to,
)
from soothe.sloop.clarification.origins import ORIGIN_EXECUTE, ORIGIN_PLAN_MODE_REVIEW
from soothe.sloop.clarification.protocol import (
    ClarificationDeferredError,
    request_from_state,
    request_to_state,
)
from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext

logger = logging.getLogger(__name__)

_EVT_CLARIFICATION_REQUESTED = "clarification_requested"
_EVT_CLARIFICATION_ANSWERED = "clarification_answered"
_EVT_CLARIFICATION_DEFERRED = "clarification_deferred"
_EVT_GOAL_UNBLOCKED = "goal_unblocked"
_QUESTION_SUMMARY_CHARS = 240


async def node_await_clarification(
    ctx: LoopRuntimeContext, state: dict[str, Any]
) -> dict[str, Any]:
    """Resolve a pending clarification by dispatching to the policy."""
    logger.info(
        "[await_clarification] node entered with relay_pending=%s",
        _relay_has_pending(state),
    )
    # Hydrate the relay from the relay_state channel so a fresh ainvoke
    # reconstructs the inbox + scratch from the checkpoint.
    # Pass the current goal_id so stale entries from a cancelled prior goal
    # are filtered out during hydration (cancel → resubmit bug fix).
    relay = getattr(ctx, "relay", None)
    relay_state = state.get("relay_state")
    if relay is not None and isinstance(relay_state, dict):
        _current_goal_id = getattr(getattr(ctx, "goal_record", None), "goal_id", None)
        relay.hydrate_from_channels(
            relay_state,
            scratch=ctx.scratch,
            current_goal_id=_current_goal_id,
        )
    pending = _head_pending_request(state, relay)
    if pending is None:
        logger.warning("[await_clarification] entered without pending clarification; no-op")
        return {"relay_state": {}}

    try:
        request = request_from_state(pending)
    except ValueError:
        logger.exception("[await_clarification] malformed pending request")
        await ctx.emit(
            "fatal_error",
            {"error": "Malformed pending clarification state", "step_id": ""},
        )
        return {
            "relay_state": {},
            "last_outcome": "fatal",
        }

    pending_dict: dict[str, Any] = (
        dict(pending) if isinstance(pending, dict) else request_to_state(request)
    )

    policy = ctx.clarification_policy
    if policy is None:
        logger.warning("[await_clarification] no clarification policy configured; deferring")
        return await _hard_defer(
            ctx,
            pending_dict,
            reason="no clarification policy configured",
            defer_kind="explicit",
            questions=request.questions,
        )

    requested_payload: dict[str, Any] = build_requested_payload(policy, request)
    if request.origin_node == ORIGIN_PLAN_MODE_REVIEW:
        _attach_plan_review_payload(requested_payload, ctx, pending)

    # Surface the paused step id so the TUI can show "awaiting answer" on the
    # existing step card instead of marking it complete. The resume ticket is
    # carried on the relay inbox head (projected by node_execute on capture).
    resume_ticket = None
    if relay is not None and relay.inbox.head_ticket is not None:
        resume_ticket = relay.inbox.head_ticket
    if resume_ticket is None:
        resume_ticket = getattr(getattr(ctx, "loop_state", None), "resume_ticket", None)
    if resume_ticket is not None:
        rt_step_id = (
            resume_ticket.get("step_id")
            if isinstance(resume_ticket, dict)
            else getattr(resume_ticket, "step_id", None)
        )
        if rt_step_id:
            requested_payload["step_id"] = str(rt_step_id)
            request = replace(request, metadata={**request.metadata, "step_id": str(rt_step_id)})

    resume_turn = bool(
        (getattr(ctx, "clarification_resume_answers", None) or [])
        or (getattr(ctx, "clarification_resume_text", None) or "").strip()
    )
    if resume_turn:
        # Tell the policy a human answer is already in flight so it consumes
        # the relay head instead of re-evaluating (and re-announcing) it.
        request = replace(request, metadata={**request.metadata, "resume_turn": True})
    if not resume_turn:
        await ctx.emit(_EVT_CLARIFICATION_REQUESTED, requested_payload)
        # The interactive policy pauses on a LangGraph ``interrupt`` below —
        # the graph channels survive via the checkpointer, but dispatch's CE
        # step DAG is in-memory only. Save now or the resume loads an empty
        # DAG and root_eval fatals on a not-green action tree.
        if ctx.ce is not None:
            try:
                await ctx.ce.save()
            except Exception:
                logger.warning("[await_clarification] CE save before pause failed", exc_info=True)
        # Mark the goal index as parked so the orphan-loop repair on the
        # next worker load preserves the running state. The manual path
        # pauses inside `policy.answer` below via a LangGraph interrupt
        # and does not flow through `park_for_clarification`.
        goal_record = getattr(ctx, "goal_record", None)
        if goal_record is not None:
            try:
                await ctx.state_manager.mark_goal_awaiting_clarification(
                    goal_record,
                    reason=request.origin_node or "clarification",
                )
            except Exception:
                logger.warning(
                    "[await_clarification] mark_goal_awaiting_clarification failed",
                    exc_info=True,
                )
    else:
        logger.info(
            "[await_clarification] resume turn; skipping clarification_requested re-emit "
            "(origin=%s)",
            request.origin_node,
        )

    try:
        answer = await policy.answer(request)
    except ClarificationDeferredError as exc:
        logger.warning("[await_clarification] policy deferred (kind=%s): %s", exc.kind, exc.reason)
        return await _hard_defer(
            ctx,
            pending_dict,
            reason=exc.reason,
            defer_kind=exc.kind,
            questions=request.questions,
        )

    if answer.defer:
        logger.warning(
            "[await_clarification] policy returned defer=True (source=%s); parking",
            answer.source,
        )
        return await _hard_defer(
            ctx,
            pending_dict,
            reason="policy returned defer=True",
            defer_kind="explicit",
            questions=request.questions,
        )

    gate = classify_gate(request.origin_node, human_attached=human_attached_to(policy))
    await ctx.emit(
        _EVT_CLARIFICATION_ANSWERED,
        {
            "source": answer.source,
            "confidence": answer.confidence,
            "defer": answer.defer,
            # Surfaces close any still-open card for this request from the
            # answers themselves (the park path's resume turn already did).
            "questions": list(request.questions),
            "answers": list(answer.answers),
            "origin_node": request.origin_node,
            "step_id": str((request.metadata or {}).get("step_id") or ""),
            "gate": gate,
        },
    )

    # IG-LOOP-021 park hygiene: the goal was parked (sloop record) before
    # the policy answered; an answered request — human or veritas — must
    # clear the park so later completion gates see a live status instead of
    # a stale `awaiting_clarification` (bf99: veritas auto-answered while the
    # record stayed parked, and the completion path raced it).
    goal_record = getattr(ctx, "goal_record", None)
    if goal_record is not None and ctx.state_manager is not None:
        try:
            await ctx.state_manager.mark_goal_clarification_resolved(goal_record)
        except Exception:
            logger.warning(
                "[await_clarification] mark_goal_clarification_resolved failed",
                exc_info=True,
            )

    unblocked = await ctx.resolve_parked_clarification(list(answer.answers))
    if unblocked:
        goal_id = getattr(request.loop_state, "goal_id", None) or getattr(ctx, "ce_goal_id", None)
        loop_id = getattr(ctx.state_manager, "loop_id", None)
        if goal_id:
            await ctx.emit(
                _EVT_GOAL_UNBLOCKED,
                {
                    "goal_id": goal_id,
                    "old_status": "awaiting_clarification",
                    "new_status": "pending",
                    "reason": "clarification resolved",
                    "loop_id": loop_id,
                },
            )
            logger.info(
                "[await_clarification] clarification resolved, goal %s unblocked (loop=%s)",
                goal_id,
                loop_id,
            )

    if resume_turn:
        # Unified follow-on contract (ask-verdict producer): a parked
        # execute-origin ask consumed on this resume turn may carry an
        # operator directive that the goal's original scope never covered.
        # Stash the literal answer so ``node_goal_completion`` can mint the
        # user-confirmed follow-on handoff when the goal finalizes on this
        # same turn — otherwise the resumed step replays the original task
        # and, when that task is already satisfied, the answer silently ends
        # the loop without ever becoming work (loop d03a incident: the
        # "Approve & implement" reply was consumed as a bare step response
        # and the loop terminated). Human answers only: a veritas fallback
        # is a guess, not an operator directive. Plan-review answers own
        # their follow-on path (approve) or terminate without one (reject).
        if request.origin_node == ORIGIN_EXECUTE and answer.source == "human":
            ctx.clarification_handoff_answer = {
                "questions": [_question_text(q) for q in request.questions],
                "answers": [str(a) for a in answer.answers],
            }
        ctx.clarification_resume_answers = None
        ctx.clarification_resume_text = None

    # Append to clarification history so veritas can reference prior Q&A
    # in subsequent clarifications for the same goal (RFC-622 enhancement).
    loop_state = getattr(ctx, "loop_state", None)
    if loop_state is not None:
        history = list(getattr(loop_state, "clarification_history", []) or [])
        history.append(
            {
                "questions": list(request.questions),
                "answers": list(answer.answers),
                "source": answer.source,
                "confidence": answer.confidence,
            }
        )
        # Cap at 20 entries to bound memory.
        if len(history) > 20:
            history = history[-20:]

    # Project the answers into relay_state so the relay owns the write path.
    # The origin node (execute / plan_review) consumes via
    # relay.consume_answer_batch.
    result: dict[str, Any] = {}
    if relay is not None:
        # RFC-634 removed the static pre-filter (the inline gates resolve
        # deterministic verdicts before any interrupt), so the station
        # resolves exactly one request per visit — no batch followers.
        result.update(
            relay.record_answers(
                [(request, answer)],  # type: ignore[list-item]
                scratch=ctx.scratch,
            )
        )
    if loop_state is not None:
        result["clarification_history"] = history
    return result


async def _hard_defer(
    ctx: LoopRuntimeContext,
    pending: dict[str, Any],
    *,
    reason: str,
    defer_kind: str,
    questions: tuple[str, ...],
) -> dict[str, Any]:
    relay = getattr(ctx, "relay", None)
    await ctx.emit(
        _EVT_CLARIFICATION_DEFERRED,
        {
            "reason": reason,
            "defer_kind": defer_kind,
            "question_summary": _summary(questions),
            "questions": list(questions),
        },
    )
    await ctx.park_for_clarification(pending, reason=reason)
    # The execute→await_user path skips record_iteration, the only other CE
    # save after graph start. Without this save the step DAG (and the parked
    # status) stay in-memory; the resume turn loads an empty DAG, the synth
    # completes a missing step, and root_eval fatals on a not-green tree.
    if ctx.ce is not None:
        try:
            await ctx.ce.save()
        except Exception:
            logger.warning("[await_clarification] CE save on park failed", exc_info=True)
    result: dict[str, Any] = {
        "last_outcome": "deferred",
    }
    if relay is not None:
        result.update(relay.project_to_channels(scratch=ctx.scratch, mark_parked_head=True))
    return result


def _relay_has_pending(state: dict[str, Any]) -> bool:
    """True when the relay_state channel has an unanswered head entry."""
    relay_state = state.get("relay_state")
    if not isinstance(relay_state, dict):
        return False
    inbox = relay_state.get("inbox")
    return isinstance(inbox, list) and bool(inbox)


def _head_pending_request(
    state: dict[str, Any],
    relay: Any,
) -> dict[str, Any] | None:
    """Read the head clarification request from the `relay_state` channel."""
    relay_state = state.get("relay_state")
    if isinstance(relay_state, dict):
        inbox = relay_state.get("inbox")
        if isinstance(inbox, list) and inbox:
            head = inbox[0]
            if isinstance(head, dict):
                request = head.get("request")
                if isinstance(request, dict):
                    return request
    return None


def _attach_plan_review_payload(
    payload: dict[str, Any],
    ctx: LoopRuntimeContext,
    pending: Any,
) -> None:
    scratch = getattr(ctx, "scratch", None)
    plan_path = getattr(scratch, "plan_draft_path", None)
    plan_markdown = getattr(scratch, "plan_draft_markdown", None)
    if not plan_path and isinstance(pending, dict):
        plan_path = pending.get("plan_path")
    if not plan_markdown and isinstance(pending, dict):
        plan_markdown = pending.get("plan_markdown")
    if plan_path:
        payload["plan_path"] = str(plan_path)
    if plan_markdown:
        payload["plan_markdown"] = str(plan_markdown)


def _summary(questions: tuple) -> str:
    # RFC-622 §9c: questions may be QuestionSpec.model_dump() dicts, not just strings.
    parts = [_question_text(q) for q in questions]
    joined = " | ".join(parts)
    if len(joined) <= _QUESTION_SUMMARY_CHARS:
        return joined
    return joined[: _QUESTION_SUMMARY_CHARS - 1] + "…"


def _question_text(question: Any) -> str:
    """Render a structured question or plain string as text."""
    if isinstance(question, dict):
        return str(question.get("question") or question.get("header") or "")
    return str(question)


def _mode_for_policy(policy: Any, *, origin_node: str | None = None) -> str:
    """Emit mode for a pending clarification — `gate_kinds` owns the rule."""
    return str(build_requested_payload(policy, origin_node=origin_node)["mode"])
