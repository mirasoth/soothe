"""Plan-mode review host module: approve / reject / refine for plan mode."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from soothe.sloop.clarification.origins import (
    ORIGIN_PLAN_MODE_REVIEW,
    PLAN_MODE_REVIEW_INTERRUPT_PREFIX,
)
from soothe.sloop.clarification.protocol import (
    ClarificationRequest,
    LoopStateView,
    request_to_state,
)
from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
from soothe.sloop.plans.artifact import (
    PLAN_TITLE_RE as _PLAN_TITLE_RE,
)
from soothe.sloop.plans.artifact import (
    parse_plan_review_answers,
    strip_empty_plan_sections,
    update_plan_artifact_status,
    write_plan_artifact,
)
from soothe.sloop.plans.plan_synthesizer import synthesize_plan
from soothe.sloop.relay.channel import recorded_answers
from soothe.sloop.state.schemas import PlanResult, mint_follow_on
from soothe.sloop.utils.goal_text import resolve_user_request
from soothe.sloop.utils.messages import last_ledger_ai_content

logger = logging.getLogger(__name__)

_PLAN_MODE_REVIEW_QUESTIONS: tuple[dict, ...] = (
    {
        "question": "Action for this plan: Approve, Reject, or Refine?",
        "header": "Plan review",
        "options": [
            # Label-only options: the plan body preview above the options
            # carries the context, so per-option prose descriptions are noise.
            {"label": "Approve"},
            {"label": "Reject"},
            {"label": "Refine"},
        ],
    },
)

# Matches the ``## Plan: <title>`` marker that the plan-mode addendum
# (``plan_mode_addendum.xml``) instructs the agent to emit as its final
# message. When present in the step's last AI message, the plan body can
# be extracted directly — no LLM synthesis call needed. Single source:
# `plans.artifact.PLAN_TITLE_RE` (imported above).


def _build_loop_state_view(ctx: LoopRuntimeContext) -> LoopStateView:
    """Build a snapshot of the loop state for the clarification request."""
    state = ctx.loop_state
    goal_record = getattr(ctx, "goal_record", None)
    user_request = resolve_user_request(state)
    plan_path = getattr(ctx.scratch, "plan_draft_path", None)
    plan_summary = plan_path or getattr(ctx.scratch, "plan_draft_markdown", None)
    if isinstance(plan_summary, str) and len(plan_summary) > 400:
        plan_summary = plan_summary[:400] + "…"
    return LoopStateView(
        goal_id=getattr(goal_record, "goal_id", "") or "",
        goal_description=user_request,
        user_request=user_request,
        iteration=getattr(state, "iteration", 0),
        intent_classification=getattr(state, "intent_classification", None),
        plan_summary=plan_summary,
        recent_step_outputs=(),
        workspace_summary=getattr(state, "workspace", None),
        active_skills=tuple(getattr(state, "activated_skill_names", []) or []),
        active_mcp_servers=tuple(getattr(state, "active_mcp_servers", []) or []),
    )


def _extract_plan_from_step_result(ctx: LoopRuntimeContext) -> str:
    """Extract a plan document from the step's final AI message.

    The plan-mode addendum instructs the planning agent to output ONLY the
    final plan document (`## Plan: <title>`) as its last message. When the
    agent followed that instruction, the step's last non-planning ledger AI
    message already contains a complete, well-structured plan — no LLM
    synthesis call is needed.

    This returns the plan body (stripped) when the `## Plan:` marker is
    present, otherwise an empty string so the caller falls back to
    `synthesize_plan`.
    """
    try:
        content = last_ledger_ai_content(ctx.loop_state)
    except Exception:
        logger.debug("[PlanModeReview] step result extraction failed", exc_info=True)
        return ""
    content = (content or "").strip()
    if not content:
        return ""
    match = _PLAN_TITLE_RE.search(content)
    if match is None:
        # Final AI message is not plan-shaped (narration / chitchat / error).
        # Let synthesis rebuild a plan from the execution evidence.
        logger.debug("[PlanModeReview] step result lacks '## Plan:' marker; will synthesize")
        return ""
    # Trim any leading preface before the plan title (agent occasionally emits
    # a short prose lead-in despite the addendum). Keep the title line onward.
    if match.start() > 0:
        content = content[match.start() :].strip()
    return content


def save_plan_draft(ctx: LoopRuntimeContext, report: str) -> str | None:
    """Write the plan draft to `.soothe/plans/` and store on scratch."""
    workspace = getattr(ctx.loop_state, "workspace", None) or ""
    if not str(workspace).strip():
        logger.warning("[PlanModeReview] No workspace; skipping plan artifact write")
        return None
    goal_record = getattr(ctx, "goal_record", None)
    try:
        path = write_plan_artifact(
            workspace,
            report,
            title=resolve_user_request(ctx.loop_state) or ctx.loop_state.goal or "plan",
            goal_id=getattr(goal_record, "goal_id", "") or "",
            loop_id=str(getattr(ctx.loop_state, "thread_id", "") or ""),
            status="draft",
        )
    except OSError:
        logger.exception("[PlanModeReview] Failed to write plan artifact")
        return None
    ctx.scratch.plan_draft_path = str(path)
    ctx.scratch.plan_draft_markdown = report
    logger.info("[PlanModeReview] Plan artifact written: %s", path)
    return str(path)


def build_plan_mode_review_pending(ctx: LoopRuntimeContext) -> dict[str, Any]:
    """Build the pending clarification payload for plan-mode review.

    Persist `plan_path` / `plan_markdown` / `plan_review_comments` on the
    pending channel so a clarification-resume turn (fresh scratch) can still
    hydrate the plan body and any pending refinement comments after a worker
    crash/restart. Also projects into `relay_state` when a relay is wired so
    the relay owns the write path.

    The relay inbox persists only the serialized request, so the plan body is
    additionally stamped on `ClarificationRequest.metadata` — the scratch
    projection is goal-tagged and is skipped for a rehydrated turn whose goal
    record differs, which used to leave the re-emitted review body-less.
    """
    from soothe.sloop.relay.ticket import ResumeTicket

    path = (getattr(ctx.scratch, "plan_draft_path", None) or "").strip()
    markdown = (getattr(ctx.scratch, "plan_draft_markdown", None) or "").strip()
    comments = (getattr(ctx.scratch, "plan_review_comments", None) or "").strip()
    review_metadata: dict[str, Any] = {}
    if path:
        review_metadata["plan_path"] = path
    if markdown:
        review_metadata["plan_markdown"] = markdown
    if comments:
        review_metadata["plan_review_comments"] = comments

    req = ClarificationRequest(
        questions=_PLAN_MODE_REVIEW_QUESTIONS,
        origin_node=ORIGIN_PLAN_MODE_REVIEW,
        origin_interrupt_id=(f"{PLAN_MODE_REVIEW_INTERRUPT_PREFIX}{uuid.uuid4().hex[:8]}"),
        loop_state=_build_loop_state_view(ctx),
        metadata=review_metadata,
    )
    pending = request_to_state(req)
    if path:
        pending["plan_path"] = path
    if markdown:
        pending["plan_markdown"] = markdown
    if comments:
        pending["plan_review_comments"] = comments
    relay = getattr(ctx, "relay", None)
    if relay is None:
        logger.warning("[PlanModeReview] no relay on context; cannot project plan review")
        return {}
    relay.inbox.enqueue(
        req,
        resume_ticket=ResumeTicket(),
        step_id=None,
        goal_id=getattr(getattr(ctx, "goal_record", None), "goal_id", None),
    )
    # project_to_channels serializes the inbox head + the current scratch
    # (plan_draft_path/markdown/comments) into relay_state.
    return relay.project_to_channels(scratch=ctx.scratch, mark_parked_head=True)


def hydrate_scratch_from_pending(ctx: LoopRuntimeContext, state: dict[str, Any]) -> None:
    """Restore plan draft and refinement comments onto scratch after a clarification-resume turn.

    The relay owns scratch projection; this delegates to
    `relay.hydrate_from_channels` which reads the `relay_state` scratch
    sub-dict and falls back to reading the plan artifact from disk when the
    markdown body is missing.
    """
    relay = getattr(ctx, "relay", None)
    relay_state = state.get("relay_state")
    if relay is not None and isinstance(relay_state, dict):
        _current_goal_id = getattr(getattr(ctx, "goal_record", None), "goal_id", None)
        relay.hydrate_from_channels(
            relay_state,
            scratch=ctx.scratch,
            current_goal_id=_current_goal_id,
        )


def _record_plan_completion_ledger(
    ctx: LoopRuntimeContext,
    plan_body: str,
) -> None:
    """Record the plan as a `goal_completion` Human–AI pair in the ledger.

    The Human message carries the goal text; the AI message carries the full
    plan body (not just the path). This replaces the intermediate
    `execute_step` messages as the canonical terminal report so subsequent
    goals see a clean plan-completion entry in the ledger projection.
    """
    if ctx.ce is None:
        logger.debug("[PlanModeReview] No CE; skipping goal_completion ledger pair")
        return
    from soothe.sloop.utils.messages import (
        LoopAIMessage,
        LoopHumanMessage,
        _record_ledger_message,
    )

    state = ctx.loop_state
    goal_text = resolve_user_request(state) or state.goal or "plan"
    iteration = getattr(state, "iteration", 0)
    thread_id = getattr(state, "thread_id", None)
    workspace = getattr(state, "workspace", None)

    human_msg = LoopHumanMessage(
        content=goal_text,
        thread_id=thread_id,
        iteration=iteration,
        goal_summary=(goal_text[:200] if goal_text else None),
        workspace=workspace,
        phase="goal_completion",
    )
    ai_msg = LoopAIMessage(
        content=plan_body,
        thread_id=thread_id,
        iteration=iteration,
        phase="goal_completion",
    )
    _record_ledger_message(ctx.ce, human_msg, "goal_completion")
    _record_ledger_message(ctx.ce, ai_msg, "goal_completion")
    logger.info(
        "[PlanModeReview] Recorded goal_completion ledger pair (plan chars=%d)",
        len(plan_body),
    )


def _record_plan_action_ledger(
    ctx: LoopRuntimeContext,
    action_text: str,
) -> None:
    """Record the user's plan review action as a new `goal_completion` AI message.

    Called on approve / reject / refine so the ledger has a record
    of the user's decision. Subsequent goals (e.g. the implementation goal
    after approve) will see this in the ledger projection.
    """
    if ctx.ce is None:
        return
    from soothe.sloop.utils.messages import (
        LoopAIMessage,
        _record_ledger_message,
    )

    state = ctx.loop_state
    ai_msg = LoopAIMessage(
        content=action_text,
        thread_id=getattr(state, "thread_id", None),
        iteration=getattr(state, "iteration", 0),
        phase="plan_review_action",
    )
    _record_ledger_message(ctx.ce, ai_msg, "plan_review_action")
    logger.info(
        "[PlanModeReview] Recorded plan action in ledger: %s",
        action_text[:120],
    )


def _relay_state_answers_cleared(relay_state: dict[str, Any]) -> dict[str, Any]:
    """Return `relay_state` with the recorded answers cleared."""
    cleared = dict(relay_state)
    cleared["answers"] = []
    return cleared


def handle_plan_mode_review_answer(
    ctx: LoopRuntimeContext,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Handle approve / reject / refine after plan-mode review.

    On approve: stash a follow-on handoff on `ctx.scratch.follow_on`
    and set `plan_approved_follow_on` so routers finalize the plan-mode goal
    (its root already completed during exploration). The daemon enqueues a
    fresh exec goal carrying the approved plan path. Record the action in the
    ledger.

    On reject: terminate the current goal outright — no follow-on goal, no plan
    result, no ledger action entry, and no completion report. `plan_rejected`
    on scratch tells the finalize node to skip completion work entirely.

    On refine: store the user's comments as `plan_review_comments` feedback
    and re-emit the plan review clarification so the goal stays in plan mode
    (`AWAIT_USER`) for further refinement.
    """
    from soothe.sloop.clarification.protocol import answer_from_state

    hydrate_scratch_from_pending(ctx, state)
    relay_state = state.get("relay_state") or {}
    answer_records = recorded_answers(relay_state) if isinstance(relay_state, dict) else []
    raw_answer = answer_records[0].get("answer") if answer_records else None
    try:
        answer = answer_from_state(raw_answer or {})
    except ValueError:
        logger.exception("[PlanModeReview] malformed plan-mode review answer")
        return {
            "relay_state": _relay_state_answers_cleared(relay_state),
            "last_outcome": "fatal",
        }

    action, comments = parse_plan_review_answers(answer.answers)
    path = getattr(ctx.scratch, "plan_draft_path", None)
    report = (getattr(ctx.scratch, "plan_draft_markdown", None) or "").strip()

    if action == "approve":
        if path:
            update_plan_artifact_status(path, "approved")
        # Bug #3: do NOT ground the approved plan onto this goal's root — the
        # plan-mode root already executed and completed (with decompose_task
        # stripped), so grounding there would leave ready_steps() empty and
        # route to an Eval step instead of executing the plan. Instead, stash
        # a follow-on handoff for the finalize node to attach to the
        # ``completed`` event; the daemon enqueues a fresh exec goal carrying
        # the approved plan path, which DISPATCH grounds onto its own fresh
        # root in agent mode (decompose_task available).
        goal_prompt = (
            resolve_user_request(ctx.loop_state)
            or ctx.loop_state.goal
            or "Execute the approved plan"
        )
        ctx.scratch.follow_on = mint_follow_on(
            goal_prompt,
            origin_mode="plan",
            plan_path=str(path) if path else None,
            confirmation="auto",
        )
        # Bug #4: ``route_after_plan_review`` routes approve → FINALIZE, and
        # ``node_goal_completion`` requires ``ctx.scratch.plan_result`` (it
        # fatally errors with "Goal completion reached without plan result" when
        # it is None). The plan-mode path skips DISPATCH, so the dispatch/agent
        # branches that normally set ``plan_result`` never ran. Build a terminal
        # PlanResult here so finalize proceeds, attaches ``follow_on`` to
        # the ``completed`` event, and enqueues the exec goal. ``status="done"``
        # marks the plan-mode goal terminal and ``require_goal_completion=False``
        # selects the ``ledger_direct`` completion strategy — the plan body is
        # already in the ledger as a ``goal_completion`` AI message (recorded by
        # ``_record_plan_completion_ledger``), so no synthesis call is needed.
        plan_body = report or (
            "Plan approved by operator. Implementation will run in a follow-on goal."
        )
        ctx.scratch.plan_result = PlanResult(
            status="done",
            goal_progress="complete",
            assessment_reasoning="Plan-mode goal: plan approved by operator.",
            plan_action="new",
            decision=None,
            next_action=goal_prompt[:500],
            full_output=plan_body,
            evidence_summary=plan_body[:2048],
            require_goal_completion=False,
        )
        ctx.scratch.plan_review_comments = None
        _record_plan_action_ledger(ctx, "Plan approved by operator.")
        logger.info("[PlanModeReview] Plan approved; follow-on exec goal enqueues on finalize")
        return _review_terminal(relay_state, "plan_approved_follow_on")

    if action == "reject":
        if path:
            update_plan_artifact_status(path, "rejected")
        # Reject ends the goal outright: no plan result, no goal-completion
        # ledger pair, no synthesis. The finalize node reads ``plan_rejected``
        # and terminates without producing a report the user did not ask for.
        ctx.scratch.plan_review_comments = None
        ctx.scratch.plan_rejected = True
        logger.info("[PlanModeReview] Plan rejected; terminating current goal without report")
        return _review_terminal(relay_state, "plan_rejected_terminal")

    if action == "refine":
        # Store the user's comments as refinement feedback for the next
        # plan-mode iteration, then re-emit the review so the goal stays in
        # plan mode (AWAIT_USER).
        ctx.scratch.plan_review_comments = comments
        action_text = (
            f"Plan refinement requested: {comments}" if comments else "Plan refinement requested."
        )
        _record_plan_action_ledger(ctx, action_text)
        logger.info("[PlanModeReview] Plan refinement requested; re-emitting review")
        out = build_plan_mode_review_pending(ctx)
        # Signal ``node_plan_review`` that a refinement re-synthesis is
        # needed. ``handle_plan_mode_review_answer`` is sync, so it cannot
        # run the async LLM synthesis itself; the node (async) consumes
        # ``ctx.scratch.plan_review_comments`` and performs the re-synthesis
        # after this function returns, then overwrites the draft.
        if (comments or "").strip():
            out["plan_refinement_requested"] = True
        return out


async def _refine_plan(ctx: LoopRuntimeContext) -> str:
    """Run a refinement re-synthesis using the operator's comments.

    Reads `ctx.scratch.plan_review_comments` and the current draft, calls
    `synthesize_plan` with both so the LLM revises the plan to address the
    feedback. Returns the revised plan text (empty on failure). Does NOT
    clear `plan_review_comments` — the caller owns lifecycle so the
    comments survive a synthesis failure for the next attempt.
    """
    comments = (getattr(ctx.scratch, "plan_review_comments", None) or "").strip()
    prior = (getattr(ctx.scratch, "plan_draft_markdown", None) or "").strip()
    if not comments or not prior:
        return ""
    synth_llm = _synthesis_llm(ctx)
    if synth_llm is None:
        logger.warning("[PlanModeReview] No synthesis model for refinement")
        return ""
    return await synthesize_plan(
        ctx,
        llm=synth_llm,
        config=ctx.strange_loop.config,
        refinement_comments=comments,
        prior_plan=prior,
    )


def _synthesis_llm(ctx: LoopRuntimeContext) -> Any:
    """Resolve the plan-synthesis model (goal synthesis model, else fast LLM).

    Single owner — the refinement and fresh-draft paths previously spelled
    this resolution (and its None-warning contract) twice.
    """
    strange_loop = ctx.strange_loop
    return strange_loop.goal_synthesis_model() or strange_loop._fast_llm


def _token_usage(ctx: LoopRuntimeContext) -> dict[str, Any]:
    """Token-usage sub-dict shared by the plan-review event payloads."""
    return {
        "total_tokens_used": ctx.loop_state.total_tokens_used,
        "token_usage_source": ctx.loop_state.token_usage_source(),
    }


def _review_terminal(relay_state: dict[str, Any] | None, flag_key: str) -> dict[str, Any]:
    """Close the review relay turn for an approve/reject terminal return.

    Both terminals reset the inbox/scratch and clear answers — the protocol
    previously spelled two hand-written copies.
    """
    return {
        "relay_state": {
            **_relay_state_answers_cleared(relay_state),
            "inbox": [],
            "scratch": {},
        },
        "intent_route": None,
        flag_key: True,
    }


async def _handle_review_resume(
    ctx: LoopRuntimeContext, state: dict[str, Any]
) -> dict[str, Any] | None:
    """Handle a clarification-resume turn's review answer, or `None`.

    Owns the resume half of `node_plan_review`: when the relay carries
    recorded answers, apply them (approve/reject/refine) and run the
    refinement loop when the user asked for it.
    """
    relay_state = state.get("relay_state") or {}
    if not (isinstance(relay_state, dict) and recorded_answers(relay_state)):
        return None
    out = handle_plan_mode_review_answer(ctx, state)
    # Refine with comments: re-synthesize the plan with the user's
    # feedback before re-emitting the review. `handle_plan_mode_review_answer`
    # is sync (it stored the comments on scratch + flagged the return);
    # the async synthesis happens here.
    if out.get("plan_refinement_requested"):
        comments = (getattr(ctx.scratch, "plan_review_comments", None) or "").strip()
        await ctx.emit(
            "plan_refinement_started",
            {
                "comments": comments[:200] if comments else "",
                **_token_usage(ctx),
            },
        )
        refined = await _refine_plan(ctx)
        if refined:
            # Overwrite the draft + artifact; the pending payload built by
            # `handle_plan_mode_review_answer` still references the *old*
            # draft, so rebuild it from the revised plan.
            path = save_plan_draft(ctx, refined)
            if not path:
                logger.warning(
                    "[PlanModeReview] Refined plan could not be written to the artifact; "
                    "re-emitting prior draft"
                )
                ctx.scratch.plan_review_comments = None
                await ctx.emit(
                    "plan_refinement_failed",
                    {"reason": "artifact_write_failed"},
                )
                return out
            _record_plan_completion_ledger(ctx, refined)
            out = build_plan_mode_review_pending(ctx)
            ctx.scratch.plan_review_comments = None
            await ctx.emit(
                "plan_refinement_completed",
                {
                    "plan_chars": len(refined),
                    **_token_usage(ctx),
                },
            )
        else:
            # Synthesis failed (empty after retries or exception) — keep the
            # old draft pending and clear the stale comments so a subsequent
            # approve does not re-trigger. Emit the prior plan so the user
            # can manually re-submit refinement comments.
            logger.warning(
                "[PlanModeReview] Refinement synthesis failed after retries; "
                "re-emitting prior draft"
            )
            ctx.scratch.plan_review_comments = None
            await ctx.emit(
                "plan_refinement_failed",
                {"reason": "empty_response_after_retries"},
            )
    return out


async def _resolve_plan_draft(ctx: LoopRuntimeContext) -> str:
    """Produce the review's plan draft (scratch → extraction → synthesis → placeholder).

    Owns the fresh-review half of `node_plan_review`. Falls back to a
    retry-inviting placeholder when every producer fails — never to raw step
    output (narration/tool results, not a plan).
    """
    plan_draft = (getattr(ctx.scratch, "plan_draft_markdown", None) or "").strip()
    if not plan_draft:
        plan_draft = _extract_plan_from_step_result(ctx)

    if not plan_draft:
        # Extraction failed: fall back to LLM-driven plan synthesis from
        # execute_step ledger evidence.
        synth_llm = _synthesis_llm(ctx)
        if synth_llm is None:
            logger.warning("[PlanModeReview] No synthesis model available")
            plan_draft = ""
        else:
            await ctx.emit("plan_synthesis_started", {**_token_usage(ctx)})
            plan_draft = await synthesize_plan(ctx, llm=synth_llm, config=ctx.strange_loop.config)
            await ctx.emit(
                "plan_synthesis_completed",
                {
                    "plan_chars": len(plan_draft),
                    **_token_usage(ctx),
                },
            )

    if not plan_draft:
        # Synthesis failed (rate limit, error, no model). Do NOT fall back to
        # raw step output — it contains narration/tool results, not a plan.
        # Emit a placeholder so the user can comment to retry.
        plan_draft = (
            "## Plan: Synthesis Failed\n\n"
            "### Goal\n"
            f"{resolve_user_request(ctx.loop_state) or ctx.loop_state.goal or 'unknown'}\n\n"
            "### Solution\n"
            "Plan synthesis from step evidence failed (rate limit or LLM error). "
            "The step execution evidence is available in the ledger.\n\n"
            "### Changes\n"
            "1. **Retry plan synthesis**\n"
            "   - Select 'Refine' below and type 'retry' to regenerate the plan.\n"
        )
        logger.warning("[PlanModeReview] Plan synthesis failed; emitting placeholder")

    return plan_draft


async def node_plan_review(ctx: LoopRuntimeContext, state: dict[str, Any]) -> dict[str, Any]:
    """Plan review graph node: collect plan, write artifact, emit clarification.

    When `interaction_mode == "plan"`, `route_after_root_eval` routes here
    instead of `FINALIZE`. This node extracts the plan from the step's final
    AI message, writes it to `.soothe/plans/`, records a `goal_completion`
    Human-AI pair, and returns a pending clarification for approve/reject/refine.
    On Refine with comments, re-synthesizes the plan via `synthesize_plan`.

    The two phases are named segments: `_handle_review_resume` (resume turn)
    and `_resolve_plan_draft` (fresh review).
    """
    out = await _handle_review_resume(ctx, state)
    if out is not None:
        return out

    plan_draft = strip_empty_plan_sections(await _resolve_plan_draft(ctx))

    path = save_plan_draft(ctx, plan_draft)
    if not path:
        logger.warning("[PlanModeReview] Failed to write plan artifact; ending goal")
        return {"last_outcome": "fatal"}

    # Record the plan as a goal_completion ledger pair (full plan body, not
    # just the path). This replaces intermediate execute_step messages as
    # the canonical terminal report for this goal.
    _record_plan_completion_ledger(ctx, plan_draft)

    # Emit the approve/reject/refine clarification.
    return build_plan_mode_review_pending(ctx)


__all__ = [
    "build_plan_mode_review_pending",
    "handle_plan_mode_review_answer",
    "hydrate_scratch_from_pending",
    "node_plan_review",
    "save_plan_draft",
]
