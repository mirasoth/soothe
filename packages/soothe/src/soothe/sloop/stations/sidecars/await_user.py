"""Loop graph node that resolves a pending clarification."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from soothe.config.constants import DEFAULT_CLARIFICATION_HISTORY_CAP
from soothe.events.catalog import (
    CLARIFICATION_ANSWERED,
    CLARIFICATION_DEFERRED,
    CLARIFICATION_REQUESTED,
    GOAL_UNBLOCKED,
)
from soothe.sloop.clarification.directive_history import (
    append_history_entry,
    cap_history,
    question_text,
)
from soothe.sloop.clarification.gate_kinds import (
    build_requested_payload,
    classify_gate,
    human_attached_to,
)
from soothe.sloop.clarification.origins import (
    ORIGIN_COVERAGE_GATE,
    ORIGIN_EXECUTE,
    ORIGIN_PLAN_MODE_REVIEW,
)
from soothe.sloop.clarification.protocol import (
    ClarificationDeferredError,
    request_from_state,
    request_to_state,
)
from soothe.sloop.orchestrator.node_base import _maybe_await
from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext

logger = logging.getLogger(__name__)


async def _snapshot_goal_step_ids(ctx: LoopRuntimeContext) -> frozenset[str]:
    """Goal DAG step ids at answer time; empty when the CE goal is unreachable."""
    ce = ctx.ce
    goal_id = ctx.ce_goal_id
    get_goal = getattr(ce, "get_goal", None) if ce is not None else None
    if not callable(get_goal) or not goal_id:
        return frozenset()
    goal = await _maybe_await(get_goal(goal_id))
    if goal is None:
        return frozenset()
    return frozenset(goal.steps.nodes)


_EVT_CLARIFICATION_REQUESTED = CLARIFICATION_REQUESTED
_EVT_CLARIFICATION_ANSWERED = CLARIFICATION_ANSWERED
_EVT_CLARIFICATION_DEFERRED = CLARIFICATION_DEFERRED
_EVT_GOAL_UNBLOCKED = GOAL_UNBLOCKED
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
        rt_step_id = resume_ticket.step_id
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
        # First-class field (legacy checkpoints carry it inside metadata;
        # `request_from_state` backfills on load).
        request = replace(request, resume_turn=True)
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
        # Park the goal for clarification (CE-first, RFC-SDK-003 §6). A park
        # failure is atomic — neither store is left parked — so hard-defer
        # instead of interrupting on an unparked goal (loop 6e19).
        try:
            await ctx.park_for_clarification(
                pending_dict,
                reason=request.origin_node or "clarification",
            )
        except Exception:
            logger.warning(
                "[await_clarification] park_for_clarification failed; hard-deferring",
                exc_info=True,
            )
            return await _hard_defer(
                ctx,
                pending_dict,
                reason="park_for_clarification failed",
                defer_kind="explicit",
                questions=request.questions,
                park=False,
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

    # IG-812 park hygiene: the goal was parked (sloop record + CE)
    # before the policy answered; an answered request — human or veritas —
    # must clear the park so later completion gates see a live status
    # instead of a stale `awaiting_clarification` (bf99: veritas auto-answered
    # while the record stayed parked, and the completion path raced it).
    # RFC-SDK-003 §6: resolve via the CE-first park/resolve methods so CE and
    # checkpoint stay in sync.
    unblocked = await ctx.resolve_clarification(list(answer.answers))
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
        # execute-origin or coverage-gate ask consumed on this resume turn may
        # carry an operator directive that the goal's original scope never
        # covered.
        # Stash the literal answer so ``node_goal_completion`` can mint the
        # user-confirmed follow-on handoff when the goal finalizes without
        # dispatching new work after the answer — otherwise the resumed step
        # replays the original task and, when that task is already satisfied,
        # the answer silently ends the loop without ever becoming work (loop
        # d03a incident: the "Approve & implement" reply was consumed as a
        # bare step response and the loop terminated). The stash expires at
        # the first DISPATCH claim beyond the answer-time step snapshot: new
        # work means the directive spawned execution, and a completed goal
        # must not offer a follow-on for already-performed work. Human
        # answers only: a veritas fallback is a guess, not an operator
        # directive. Plan-review answers own their follow-on path (approve)
        # or terminate without one (reject).
        if (
            request.origin_node in (ORIGIN_EXECUTE, ORIGIN_COVERAGE_GATE)
            and answer.source == "human"
        ):
            ctx.clarification_handoff_answer = {
                "questions": [_question_text(q) for q in request.questions],
                "answers": [str(a) for a in answer.answers],
            }
            ctx.clarification_handoff_answer_step_ids = await _snapshot_goal_step_ids(ctx)
        ctx.clarification_resume_answers = None
        ctx.clarification_resume_text = None

    # IG-843: the graph channel is the durable history authority (Rule 15).
    # `ctx.loop_state` is rebuilt per `run()` — including clarification-resume
    # turns — so basing the append on it clobbered the persisted history and
    # renumbered directives (loop 9ed4: H1 flipped from "Cleanse then commit"
    # to "No, just verify" mid-goal). Append onto the channel value, falling
    # back to the in-memory state only when the channel has nothing yet.
    channel_history = state.get("clarification_history")
    loop_state = getattr(ctx, "loop_state", None)
    if channel_history is not None:
        history = list(channel_history)
    else:
        history = list(getattr(loop_state, "clarification_history", []) or [])
    append_history_entry(
        history,
        questions=list(request.questions),
        answers=list(answer.answers),
        source=answer.source,
        confidence=answer.confidence,
    )
    history = cap_history(history, DEFAULT_CLARIFICATION_HISTORY_CAP)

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
    # Mirror onto the in-memory LoopState for same-turn readers (veritas view),
    # then patch the channel with the appended history.
    if loop_state is not None:
        try:
            loop_state.clarification_history = list(history)
        except AttributeError:
            logger.debug("[await_clarification] cannot mirror history; loop state read-only")
    result["clarification_history"] = history
    return result


async def _hard_defer(
    ctx: LoopRuntimeContext,
    pending: dict[str, Any],
    *,
    reason: str,
    defer_kind: str,
    questions: tuple[str, ...],
    park: bool = True,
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
    if park:
        # A park failure is atomic (neither store is parked), so a degraded
        # defer path must not crash the node — log and keep the relay head.
        try:
            await ctx.park_for_clarification(pending, reason=reason)
        except Exception:
            logger.warning("[await_clarification] park_for_clarification failed", exc_info=True)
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
    """Attach the plan body to a plan-review `clarification_requested` payload.

    Sources, in order: live scratch (same turn), the pending dict keys, then
    the request metadata. The metadata leg matters on a rehydrated turn: the
    scratch projection is goal-tagged and is skipped when the goal record
    differs, and `pending` here is the serialized *request*, which carries the
    plan body only on its metadata.
    """
    scratch = getattr(ctx, "scratch", None)
    plan_path = getattr(scratch, "plan_draft_path", None)
    plan_markdown = getattr(scratch, "plan_draft_markdown", None)
    metadata = pending.get("metadata") if isinstance(pending, dict) else None
    if not isinstance(metadata, dict):
        metadata = {}
    if not plan_path and isinstance(pending, dict):
        plan_path = pending.get("plan_path") or metadata.get("plan_path")
    if not plan_markdown and isinstance(pending, dict):
        plan_markdown = pending.get("plan_markdown") or metadata.get("plan_markdown")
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
    """Render a structured question or plain string as text.

    Single source: `clarification.directive_history.question_text` (three
    byte-identical copies previously lived in three modules).
    """
    return question_text(question)


def _mode_for_policy(policy: Any, *, origin_node: str | None = None) -> str:
    """Emit mode for a pending clarification — `gate_kinds` owns the rule."""
    return str(build_requested_payload(policy, origin_node=origin_node)["mode"])
