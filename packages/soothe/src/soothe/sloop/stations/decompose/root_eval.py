"""ROOT_EVAL station: insert/skip gate for Eval steps."""

from __future__ import annotations

import logging
from typing import Any

from soothe.sloop.clarification.directive_history import (
    answer_directive_id,
    human_directive_ids,
    is_human_directive_answer,
    is_real_answer,
    normalize_directive_ids,
    question_text,
)
from soothe.sloop.eval.coverage_gate import signal_lines
from soothe.sloop.orchestrator.node_base import (
    LoopNode,
    NodeResult,
    RouteDecision,
    _maybe_await,
)
from soothe.sloop.orchestrator.runtime_context import (
    READONLY_INTERACTION_MODES,
    LoopRuntimeContext,
)
from soothe.sloop.orchestrator.stations import DISPATCH, FINALIZE, ROOT_EVAL, ROUTE_FATAL
from soothe.sloop.state.schemas import allocate_plan_id
from soothe.sloop.utils.config_keys import positive_config_int
from soothe.sloop.utils.goal_text import resolve_user_request

logger = logging.getLogger(__name__)


async def _record_ce_step_status(
    ctx: LoopRuntimeContext,
    goal_id: str,
    *,
    kind: str,
    status: str,
    step_id: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """Record a direct StepDAG status mutation on CE with instant persistence."""
    ce = ctx.ce
    if ce is None:
        return
    try:
        await _maybe_await(
            ce.record_status_event(
                goal_id, kind=kind, status=status, step_id=step_id, detail=detail
            )
        )
    except Exception:
        logger.warning("[root_eval] CE status event failed for step %s", step_id, exc_info=True)
        ce.defer_save()


async def _try_auto_to_manual_fallback(
    ctx: LoopRuntimeContext,
    goal: Any,
) -> NodeResult | None:
    """Reset failed steps and switch to manual clarification when possible.

    Returns a dispatch NodeResult, or None when not applicable.
    """
    policy = getattr(ctx, "clarification_policy", None)
    if policy is None:
        return None
    try:
        from soothe.sloop.clarification.auto import AutoClarificationPolicy

        if not isinstance(policy, AutoClarificationPolicy):
            return None
    except ImportError:
        return None
    if getattr(policy, "_interactive_fallback", None) is None:
        return None
    failed_steps = [node for node in goal.steps.nodes.values() if node.status == "failed"]
    if not failed_steps:
        return None
    swapped = ctx.strange_loop.set_clarification_mode("manual")
    if not swapped:
        logger.warning("[root_eval] auto→manual fallback: mode swap failed; fatal")
        return None
    for node in failed_steps:
        goal.steps.reset_failed_step(node.id)
        await _record_ce_step_status(
            ctx, goal.id, kind="step_reset", status="pending", step_id=node.id
        )
    logger.info(
        "[root_eval] auto→manual fallback: reset %d failed step(s), routing to dispatch",
        len(failed_steps),
    )
    return NodeResult(payload={"root_eval_route": "dispatch"})


async def _try_failed_step_retry(
    ctx: LoopRuntimeContext,
    goal: Any,
) -> NodeResult | None:
    """Reset failed steps for re-dispatch when the retry budget remains.

    Applies in all interaction modes (read-only finalize boundary and the
    normal agent-mode failed-step boundary). Each reset re-dispatches the
    same step id, so the executor re-enters the step's prior fork thread and
    the historical tool calls / session history carry over (continuation
    instead of a hard failure).

    Returns a dispatch NodeResult if any failed step was reset, else None.
    """
    try:
        max_retries = int(ctx.strange_loop.config.agent.loop.max_step_retries)
    except (AttributeError, TypeError, ValueError):
        # Config missing or non-numeric (mocked contexts) — keep the
        # pre-existing fallback/finalize behavior instead of retrying.
        return None
    if max_retries <= 0:
        return None

    # Re-dispatch consumes a DISPATCH wave; when waves are exhausted, do not
    # spin the root_eval ↔ dispatch cycle (same rationale as the ready-steps
    # guard below) — fall through to fallback/finalize instead.
    exhausted, wave, max_waves = dispatch_wave_budget(ctx)
    if exhausted:
        logger.warning(
            "[root_eval] step retry budget remains but dispatch waves exhausted "
            "(%d>=%d); not re-dispatching",
            wave,
            max_waves,
        )
        return None

    failed_steps = [n for n in goal.steps.nodes.values() if n.status == "failed"]
    retried: list[Any] = []
    for n in failed_steps:
        if n.retry_count >= max_retries:
            continue
        goal.steps.reset_failed_step(n.id)
        n.retry_count += 1
        retried.append(n)
        await _record_ce_step_status(
            ctx,
            goal.id,
            kind="step_reset",
            status="pending",
            step_id=n.id,
            detail={"retry_count": n.retry_count, "max_retries": max_retries},
        )
        logger.info(
            "[root_eval] step retry: reset %s (retry_count=%d/%d)",
            n.id,
            n.retry_count,
            max_retries,
        )
    if not retried:
        if failed_steps:
            logger.warning(
                "[root_eval] retry budget exhausted for %d failed step(s)",
                len(failed_steps),
            )
        return None
    return NodeResult(payload={"root_eval_route": "dispatch"})


def dispatch_wave_budget(ctx: LoopRuntimeContext) -> tuple[bool, int, int]:
    """Whether DISPATCH has hit its ``max_waves`` cap for the current goal.

    Single source of the wave-budget check — ``DispatchNode.process`` calls
    this too, so ROOT_EVAL's break-the-spin guard can never drift from the
    cap DISPATCH itself enforces (the spin burns the whole LangGraph
    recursion budget on one goal when ``max_waves`` is reached while the
    action tree still has ready non-eval steps).

    Returns ``(exhausted, wave, max_waves)``.
    """
    dec_cfg = getattr(ctx.strange_loop.config.agent.loop, "decompose", None)
    max_waves = positive_config_int(getattr(dec_cfg, "max_waves", 10) if dec_cfg else 10, 10)
    wave = positive_config_int(getattr(ctx.loop_state, "iteration", 0), 0, minimum=0)
    return wave >= max_waves, wave, max_waves


async def _settle_pce_monitor(ctx: LoopRuntimeContext) -> None:
    """Bounded wait for in-flight PCE boundary passes.

    Step-completion events fire just before this gate runs; the boundary
    pass takes seconds (LLM). Settling lets the gate read the fresh
    completion signal instead of deciding without it. Fail-open: no
    monitor, no config, or timeout simply proceeds.
    """
    import contextlib

    from soothe.sloop.pce.events import lookup_monitor

    monitor = lookup_monitor(getattr(ctx.state_manager, "loop_id", None))
    if monitor is None:
        return
    timeout = 0.0
    try:
        timeout = float(
            getattr(ctx.strange_loop.config.agent.loop.pce, "gate_settle_timeout_s", 0) or 0
        )
    except AttributeError:
        return
    if timeout > 0:
        with contextlib.suppress(Exception):
            await monitor.settle(timeout)


def _question_text(question: Any) -> str:
    """Render a structured question or plain string as text.

    Single source: `clarification.directive_history.question_text` (three
    byte-identical copies previously lived in three modules).
    """
    return question_text(question)


def _human_directive_ids(history: Any) -> list[str]:
    """Stored identifiers of human-answered clarification Q&A pairs.

    Ids are assigned at write time and stored on the entry, so a trimmed or
    rewritten history never renumbers them (loop 9ed4 saw `H1` flip meaning
    mid-goal). ROOT_EVAL uses these to check that a `complete=true` verdict
    explicitly accounted for every operator directive.
    """
    return human_directive_ids(history)


def _format_prior_clarifications(history: Any) -> str:
    """Format clarification history into a section for the eval envelope.

    Returns an empty string when the history is empty or contains only
    autopilot retry sentinels (which are not real answers). Human answers are
    authoritative goal scope: the eval LLM must not re-ask them and must emit
    continuation subtasks when the chosen option is not yet reflected in the
    step history.
    """
    if not history:
        return ""
    normalize_directive_ids(history)
    lines: list[str] = []
    directive_ids: list[str] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        questions = item.get("questions") or []
        answers = item.get("answers") or []
        source = item.get("source", "unknown")
        confidence = item.get("confidence")
        for i in range(max(len(questions), len(answers))):
            q = _question_text(questions[i]) if i < len(questions) else "(no question)"
            a = str(answers[i]) if i < len(answers) else "(no answer)"
            # Single source for "not a real answer": retry/bypass provenance
            # or any sentinel spelling (the old local `_RETRY_SENTINEL`
            # short-form check let the long veritas sentinel through).
            if not is_real_answer(str(source), a):
                continue
            conf_str = f" (conf={confidence:.2f})" if confidence is not None else ""
            tag = ""
            if is_human_directive_answer(source, a):
                directive_id = answer_directive_id(item, i)
                if directive_id is not None:
                    tag = f" [{directive_id}] HUMAN DIRECTIVE — in-scope goal extension"
                    directive_ids.append(directive_id)
            lines.append(f"Q: {q}\nA: {a} [source={source}{conf_str}]{tag}")
    if not lines:
        return ""
    ack_line = ""
    if directive_ids:
        ack_line = (
            "\nA complete=true verdict MUST list every human "
            "directive in acknowledged_human_directives (expected: "
            + ", ".join(directive_ids)
            + "). A directive whose work is absent from the step history "
            "requires complete=false with remaining_subtasks."
        )
    return (
        "\n\nPRIOR CLARIFICATIONS (you already asked these and they were "
        "answered — do NOT re-ask; use the answers to decide coverage or "
        "emit remaining_subtasks that implement the chosen approach):\n"
        + "\n".join(lines)
        + ack_line
    )


def _eval_lineage_lines(node: Any, nodes: list[Any]) -> str:
    """Render one Eval node's recorded verdict and its spawned children.

    The previous Eval rounds' verdicts and the steps they spawned are the
    lineage the next audit must see: without them a reworded recommendation
    from an old close report re-entered as new work (loop 9ed4 ran the same
    scope three times under three titles).
    """
    if node.kind != "eval":
        return ""
    parts: list[str] = []
    outcome = node.execution.outcome if node.execution is not None else None
    verdict = outcome.get("coverage_verdict") if isinstance(outcome, dict) else None
    if isinstance(verdict, dict):
        reasoning = " ".join(str(verdict.get("reasoning") or "").split())[:240]
        parts.append(f"  verdict=complete={verdict.get('complete')} reasoning={reasoning!r}")
    children = [c for c in nodes if c.parent_step_id == node.id and c.kind != "eval"]
    if children:
        rendered = ", ".join(
            f"{c.id}[{c.status}"
            + (
                f", goal_portion_complete={c.close_report.goal_portion_complete}"
                if c.close_report is not None
                else ""
            )
            + (
                ", unassessed"
                if c.close_report is not None
                and getattr(c.close_report, "assessment_unavailable", False)
                else ""
            )
            + f"]: {c.description}"
            for c in children
        )
        parts.append(f"  spawned={rendered}")
    return "\n".join(parts)


# IG-843: bound the outcome preview rendered per step row. The full outcome
# (step envelope, prior-AI tails, metrics) rides the ledger; the audit prompt
# needs only the structured tail (loop 9ed4: a one-tool verdict consumed
# 46.6k input tokens largely re-reading full briefs).
_OUTCOME_PREVIEW_CAP = 240


def _compact_outcome(outcome: Any) -> str:
    """Render one step's outcome as a bounded structured preview.

    Final answer tail, last non-bookkeeping action tool, landed evidence
    (files changed / verification result) via the shared renderer.
    """
    if not isinstance(outcome, dict):
        return "(none)"
    from soothe.sloop.eval.outcome_preview import render_outcome_parts

    parts = render_outcome_parts(
        outcome,
        preview_cap=_OUTCOME_PREVIEW_CAP,
        include_error=True,
    )
    return "{" + ", ".join(parts) + "}"


def _eval_envelope(
    goal_text: str,
    nodes: list[Any],
    prior_clarifications: Any = None,
) -> str:
    rows: list[str] = []
    for node in nodes:
        close = node.close_report.model_dump() if node.close_report is not None else None
        close_text = f"close_report={close or '(none)'}"
        if node.close_report is not None and getattr(
            node.close_report, "assessment_unavailable", False
        ):
            close_text += (
                " [UNTRUSTED: assessment unavailable — neither completion nor gap "
                "evidence; run one decisive verification if this step bears on the "
                "verdict]"
            )
        outcome = node.execution.outcome if node.execution is not None else None
        derived = (
            f"\n  derived_from={list(node.derived_from_step_ids)}"
            if node.derived_from_step_ids
            else ""
        )
        rows.append(
            f"- {node.id} kind={node.kind} status={node.status}: {node.description}\n"
            f"  expected={node.expected_output or '(unspecified)'}\n"
            f"  {close_text}\n"
            f"  outcome={_compact_outcome(outcome)}"
            f"{derived}\n"
            f"{_eval_lineage_lines(node, nodes)}".rstrip("\n")
        )
    history = "\n".join(rows)
    prior_section = _format_prior_clarifications(prior_clarifications)
    return (
        "Assess whether the ORIGINAL USER GOAL below is fully achieved. This is "
        "a coverage audit, not a work session — produce a verdict quickly.\n\n"
        "How to proceed:\n"
        "1. Read the step history and close reports below first. Each outcome "
        "shows the step's final answer preview, its last meaningful action "
        "tool, and landed evidence (files_changed / verification) when present.\n"
        "2. Run a verification command ONLY if coverage cannot be determined "
        "from the evidence shown — run the single most decisive check, not a "
        "battery of exploratory calls.\n"
        "3. If you have called 2+ tools without a verdict, stop and decide "
        "based on what you have.\n"
        "4. Do NOT implement, edit files, browse the codebase, or write "
        "reports — those are out of scope for this step.\n"
        "5. Conclude with exactly one coverage_verdict tool call: complete=true "
        "when the goal AND every human directive below are fully achieved, or "
        "complete=false with explicit remaining_subtasks (in_scope=true, "
        "necessary_for_user_goal=true) when in-scope work remains. Never write "
        "the verdict as prose — a prose verdict is treated as unconfirmed and "
        "forces a re-audit.\n"
        "6. A close_report marked UNTRUSTED (assessment unavailable) is "
        "neither evidence of completion nor of a gap: if that step bears on "
        "the verdict, run one decisive verification before relying on it.\n"
        "7. Never emit a continuation duplicating an executed step that has "
        "landed evidence (files_changed / verification in its outcome): cite "
        "that evidence and mark complete when nothing actionable remains; "
        "emit a subtask only for a genuinely missing scope.\n\n"
        f"ORIGINAL USER GOAL:\n{goal_text}\n\n"
        f"INTRA-GOAL STEP HISTORY:\n{history}"
        f"{prior_section}"
    )


def _eval_envelope_with_signals(
    goal_text: str,
    nodes: list[Any],
    goal: Any,
    prior_clarifications: Any = None,
) -> str:
    """Eval envelope plus unconsumed PCE signals as untrusted evidence."""
    envelope = _eval_envelope(goal_text, nodes, prior_clarifications)
    lines = signal_lines(goal)
    if not lines:
        return envelope
    return (
        envelope
        + "\n\nPCE COVERAGE SIGNALS (untrusted, from the loop monitor):\n"
        + "\n".join(lines)
    )


def _eval_verdict_complete(latest: Any, *, human_directive_ids: list[str] | None = None) -> bool:
    """Return True when the latest Eval recorded a complete coverage verdict.

    Reads the structured ``coverage_verdict`` dict carried on the Eval step's
    execution outcome (queued by the coverage_verdict tool). A missing or
    incomplete verdict is NOT complete — callers must re-audit rather than
    finalize, so prose-only verdicts cannot silently close a goal. A
    ``complete=true`` verdict must also acknowledge every human directive in
    ``acknowledged_human_directives``; an unacknowledged operator answer is
    authoritative goal scope and forces a re-audit.
    """
    outcome = latest.execution.outcome if latest.execution is not None else None
    if not isinstance(outcome, dict):
        return False
    verdict = outcome.get("coverage_verdict")
    if not (isinstance(verdict, dict) and bool(verdict.get("complete"))):
        return False
    expected = set(human_directive_ids or [])
    if not expected:
        return True
    acknowledged = verdict.get("acknowledged_human_directives")
    if not isinstance(acknowledged, list):
        return False
    return expected <= {str(item) for item in acknowledged}


async def _emit_dag_idle_rail_event(
    ctx: LoopRuntimeContext,
    goal: Any,
) -> None:
    """Emit a dag_idle RailEvent when the action tree is green and idle.

    Fires once at the coverage-ready gate so rail rules can trigger
    complete_job or review/qa transitions. Reads `ctx.rail_interpreter`;
    no-op when unbound. Handle failures are logged and swallowed so a rail
    rule error never blocks the ROOT_EVAL decision.

    Args:
        ctx: Loop runtime context carrying the rail interpreter.
        goal: CE goal whose `steps` StepDAG is coverage-ready.
    """
    rail = ctx.rail_interpreter
    goal_id = ctx.ce_goal_id
    if rail is None or not goal_id:
        return
    from soothe.rails.interpreter import RailEvent

    event = RailEvent(
        name="dag_idle",
        job_id=goal_id,
        goal_id=goal_id,
        payload={
            "completed_step_ids": sorted(goal.steps.completed_step_ids()),
            "failed_step_ids": sorted(goal.steps.failed_step_ids()),
            "decomposed_step_ids": sorted(goal.steps.decomposed_step_ids()),
            "node_count": len(goal.steps.nodes),
        },
    )
    try:
        await rail.handle(event)
    except Exception:
        logger.warning("[root_eval] RailEvent dag_idle handle failed", exc_info=True)


def _sibling_dependency_shape(children: list[Any]) -> tuple[bool, int, int]:
    """(sequential_only, independent_children, deepest_chain_len) over siblings."""
    ids = {c.id for c in children}
    sibling_deps = {
        c.id: [d for d in (c.dependencies or []) if d in ids and d != c.id] for c in children
    }
    independent = sum(1 for deps in sibling_deps.values() if not deps)

    def chain_len(node_id: str, seen: frozenset[str] = frozenset()) -> int:
        best = 0
        for dep in sibling_deps.get(node_id, []):
            if dep not in seen:
                best = max(best, chain_len(dep, seen | {node_id}))
        return 1 + best

    deepest = max((chain_len(c.id) for c in children), default=0)
    sequential_only = (
        len(children) >= 2
        and all(len(deps) <= 1 for deps in sibling_deps.values())
        and independent == 1
        and deepest == len(children)
    )
    return sequential_only, independent, deepest


async def _record_decompose_quality(ctx: LoopRuntimeContext, goal: Any) -> None:
    """Append DecomposeQuality records for terminal decomposed parents.

    Signal-only: computed from the StepDAG at action-tree green; idempotent
    per parent; ring-bounded. Never gates execution.
    """
    from soothe.context.models import DecomposeQuality

    cfg = getattr(ctx.strange_loop.config.agent.loop, "decompose", None)
    ring_size = positive_config_int(getattr(cfg, "quality_ring_size", 20), 20)
    recorded = {q.parent_step_id for q in goal.decompose_quality}
    appended = False
    for parent in goal.steps.nodes.values():
        if parent.status != "decomposed" or parent.id in recorded:
            continue
        children = [
            n
            for n in goal.steps.nodes.values()
            if n.parent_step_id == parent.id or parent.id in (n.secondary_parent_step_ids or [])
        ]
        if not children or any(c.status in ("pending", "active", "decomposed") for c in children):
            continue
        sequential_only, independent, deepest = _sibling_dependency_shape(children)
        record = DecomposeQuality(
            parent_step_id=parent.id,
            child_count=len(children),
            single_child=len(children) == 1,
            sequential_only=sequential_only,
            independent_children=independent,
            deepest_chain_len=deepest,
            child_failures=sum(1 for c in children if c.status == "failed"),
            child_retries=sum(c.retry_count for c in children),
            child_tool_calls_sum=sum(
                (c.execution.tool_call_count if c.execution else 0) for c in children
            ),
            child_duration_ms_sum=sum(
                (c.execution.duration_ms if c.execution else 0) for c in children
            ),
        )
        goal.decompose_quality.append(record)
        appended = True
        logger.info(
            "[root_eval] decompose_quality parent=%s children=%d single=%s seq_only=%s "
            "independent=%d deepest=%d",
            parent.id,
            record.child_count,
            record.single_child,
            record.sequential_only,
            record.independent_children,
            record.deepest_chain_len,
        )
        try:
            await ctx.emit("decompose_quality", record.model_dump(mode="python"))
        except Exception:
            logger.debug("[root_eval] decompose_quality event emit failed", exc_info=True)
    if appended:
        if len(goal.decompose_quality) > ring_size:
            del goal.decompose_quality[: len(goal.decompose_quality) - ring_size]
        ctx.ce.defer_save()


class RootEvalNode(LoopNode):
    """Insert a fresh Eval StepNode when coverage audit is required."""

    station = ROOT_EVAL
    call_kind = None

    async def process(
        self,
        ctx: LoopRuntimeContext,
        state: dict[str, Any],
        messages: list,
    ) -> NodeResult:
        """Evaluate root goal completion: retry, dispatch, or finalize."""
        if getattr(ctx, "interaction_mode", None) in READONLY_INTERACTION_MODES:
            # Retry failed steps before finalizing in read-only modes.
            if ctx.ce is not None and ctx.ce_goal_id:
                goal = await _maybe_await(ctx.ce.get_goal(ctx.ce_goal_id))
                if goal is not None:
                    retry_result = await _try_failed_step_retry(ctx, goal)
                    if retry_result is not None:
                        return retry_result
            logger.info(
                "[root_eval] %s interaction mode; skip Eval; finalize",
                ctx.interaction_mode,
            )
            return NodeResult(payload={"root_eval_route": FINALIZE})
        if ctx.ce is not None and ctx.ce_goal_id:
            goal = await _maybe_await(ctx.ce.get_goal(ctx.ce_goal_id))
            if goal is not None:
                if any(n.status == "failed" for n in goal.steps.nodes.values()):
                    logger.warning("[root_eval] unresolved failed steps present")
                    # Continuation: re-plan the failed goal by resetting the
                    # failed steps and re-dispatching them on their prior fork
                    # threads while the eval-boundary retry budget remains.
                    # A hard failure (fallback/fatal) is the last resort after
                    # the budget is exhausted.
                    retry_result = await _try_failed_step_retry(ctx, goal)
                    if retry_result is not None:
                        return retry_result
                    fallback = await _try_auto_to_manual_fallback(ctx, goal)
                    if fallback is not None:
                        return fallback
                    return NodeResult(payload={"root_eval_route": ROUTE_FATAL})
                if not goal.steps.action_tree_green():
                    if goal.steps.ready_steps():
                        # When DISPATCH waves are exhausted, DISPATCH rejects
                        # non-eval ready steps (max_waves cap) and bounces back
                        # here, which sees the same ready steps and routes to
                        # DISPATCH again — an unbounded root_eval↔dispatch cycle
                        # that exhausts the LangGraph recursion limit and aborts
                        # the whole loop. When waves are exhausted, fall through
                        # to coverage Eval insertion / finalize so the goal is
                        # assessed from the work done so far instead of spinning.
                        exhausted, wave, max_waves = dispatch_wave_budget(ctx)
                        if not exhausted:
                            return NodeResult(payload={"root_eval_route": DISPATCH})
                        logger.info(
                            "[root_eval] action tree not green but waves exhausted "
                            "(%d>=%d); assess coverage via Eval instead of cycling "
                            "to DISPATCH",
                            wave,
                            max_waves,
                        )
                        # Fall through to Eval insertion below.
                    else:
                        logger.warning("[root_eval] action tree not green and no ready steps")
                        return NodeResult(payload={"root_eval_route": ROUTE_FATAL})

                # RFC-231 LoopRail: action tree is green and no pending action
                # steps remain. Emit dag_idle so rail rules can trigger
                # complete_job or review/qa transitions before coverage Eval.
                # Skip dag_idle when the tree isn't green (waves-exhausted fall
                # through above) so rail rules don't fire a false complete_job.
                if goal.steps.action_tree_green():
                    await _emit_dag_idle_rail_event(ctx, goal)
                    await _record_decompose_quality(ctx, goal)

                # RFC-SLP-005: let in-flight boundary passes (step
                # completion) land their signal before the gate decides.
                await _settle_pce_monitor(ctx)

                history = state.get("clarification_history")
                if history is None:
                    history = getattr(ctx.loop_state, "clarification_history", None)
                human_directive_ids = _human_directive_ids(history)
                latest = goal.steps.latest_eval()
                if latest is not None:
                    if latest.status in ("pending", "active"):
                        return NodeResult(payload={"root_eval_route": DISPATCH})
                    if latest.status == "completed":
                        if _eval_verdict_complete(latest, human_directive_ids=human_directive_ids):
                            logger.info("[root_eval] latest Eval verdict=complete; finalize")
                            return NodeResult(payload={"root_eval_route": FINALIZE})
                        logger.warning(
                            "[root_eval] latest Eval completed without an "
                            "acknowledging complete verdict (human directives=%s)",
                            human_directive_ids,
                        )

                # One evidence-driven gate decides whether to insert the next
                # Eval. Deterministic short-circuits cost nothing; everything
                # else goes through the TypeSafe → LLM decision chain with the
                # full evidence bundle. See coverage_gate.py.
                from soothe.sloop.eval.coverage_gate import decide_coverage_eval

                user_goal = resolve_user_request(ctx.loop_state) or goal.description
                envelope = _eval_envelope_with_signals(
                    user_goal,
                    list(goal.steps.nodes.values()),
                    goal,
                    prior_clarifications=history,
                )
                evaluation = await decide_coverage_eval(
                    ctx=ctx,
                    goal=goal,
                    user_goal=user_goal,
                    latest=latest,
                    envelope=envelope,
                    human_directive_ids=human_directive_ids,
                )
                if evaluation is False:
                    return NodeResult(payload={"root_eval_route": FINALIZE})
                if evaluation == "stagnated":
                    logger.warning("[root_eval] no new evidence since last Eval; finalize")
                    return NodeResult(payload={"root_eval_route": FINALIZE})

                # IG-843: the triggering signals have now reached the auditor
                # (rendered in the envelope) — mark them consumed so a stale
                # `coverage_gap` cannot re-trigger and re-feed every later
                # boundary (loop 9ed4's signals stayed unconsumed forever).
                from soothe.sloop.eval.coverage_gate import (
                    audit_signals,
                    consume_signals,
                )

                consume_signals(goal, "eval", audit_signals(goal))
                ctx.ce.defer_save()

                eval_cfg = getattr(ctx.strange_loop.config.agent.loop, "eval", None)
                max_rounds = positive_config_int(
                    getattr(eval_cfg, "max_eval_rounds", 10),
                    10,
                )
                eval_round = sum(1 for node in goal.steps.nodes.values() if node.kind == "eval")
                if eval_round >= max_rounds:
                    logger.warning("[root_eval] max Eval rounds reached")
                    return NodeResult(payload={"root_eval_route": ROUTE_FATAL})

                from soothe.context.models import StepNode

                root = next(
                    (node for node in goal.steps.nodes.values() if node.parent_step_id is None),
                    None,
                )
                eval_node = StepNode(
                    id=f"{allocate_plan_id()}-EVAL",
                    description="Evaluate user-goal coverage",
                    full_description=envelope,
                    expected_output="Structured coverage_verdict (complete or continuation subtasks)",
                    status="pending",
                    parent_step_id=root.id if root is not None else None,
                    plan_iteration=eval_round + 1,
                    kind="eval",
                )
                await _maybe_await(ctx.ce.add_step(ctx.ce_goal_id, eval_node))
                logger.info("[root_eval] inserted Eval step %s", eval_node.id)
                return NodeResult(payload={"root_eval_route": DISPATCH})

        logger.info("[root_eval] no CE; finalize")
        return NodeResult(payload={"root_eval_route": FINALIZE})

    def post(
        self,
        ctx: LoopRuntimeContext,
        state: dict[str, Any],
        result: NodeResult,
    ) -> RouteDecision:
        """Route based on root-eval decision: dispatch, finalize, or fatal."""
        payload = result.payload if isinstance(result.payload, dict) else {}
        route = str(payload.get("root_eval_route") or "finalize")
        patch = {"root_eval_route": route}
        if route == "fatal":
            patch["last_outcome"] = "fatal"
        return RouteDecision(
            kind="proceed",
            state_patch=patch,
        )


node = RootEvalNode()
