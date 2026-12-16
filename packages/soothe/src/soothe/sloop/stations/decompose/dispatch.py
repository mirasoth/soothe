"""DISPATCH station: claim CE ready steps into an execute decision."""

from __future__ import annotations

import logging
from typing import Any

from soothe.context.models import StepNode
from soothe.sloop.orchestrator.node_base import (
    LoopNode,
    NodeResult,
    RouteDecision,
    _maybe_await,
)
from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
from soothe.sloop.orchestrator.stations import DISPATCH
from soothe.sloop.state.schemas import (
    AgentDecision,
    PlanResult,
    StepAction,
    allocate_plan_id,
)
from soothe.sloop.utils.config_keys import positive_config_int
from soothe.sloop.utils.goal_text import (
    resolve_execution_goal_text,
    resolve_user_request,
)
from soothe.sloop.utils.step_title import ROOT_STEP_TITLE, preview_step_title

logger = logging.getLogger(__name__)

# Step statuses that still need work. `plan_decision.total_steps` counts
# these so dependency-blocked steps (not yet claimable) are visible in the
# plan size instead of appearing only when their dependencies resolve.
_ACTIONABLE_STEP_STATUSES = frozenset({"pending", "active", "failed"})


def open_step_count(goal: Any) -> int:
    """Count actionable (pending/active/failed) steps in the goal DAG."""
    return sum(1 for node in goal.steps.nodes.values() if node.status in _ACTIONABLE_STEP_STATUSES)


def _forced_complexity(ctx: LoopRuntimeContext) -> str:
    """Wire-safe string of the client-forced task complexity, or empty."""
    routing = getattr(ctx.loop_state, "routing_classification", None)
    raw = getattr(routing, "task_complexity", None)
    return str(getattr(raw, "value", raw) or "").strip().lower()


def _decompose_cfg(ctx: LoopRuntimeContext) -> Any:
    return getattr(ctx.strange_loop.config.agent.loop, "decompose", None)


def _step_action_from_node(node: StepNode) -> StepAction:
    hint = node.execution_hint if node.execution_hint is not None else "auto"
    kind = node.kind if node.kind in ("action", "ask_user", "eval") else "action"
    title = (node.description or "").strip() or node.id
    full = (node.full_description or node.description or "").strip() or node.id
    return StepAction(
        id=node.id,
        description=title,
        full_description=full,
        expected_output=node.expected_output,
        dependencies=list(node.dependencies) or None,
        execution_hint=hint,
        kind=kind,  # type: ignore[arg-type]
        is_dag_root=node.parent_step_id is None,
        task_complexity=node.task_complexity,
    )


def _drop_stale_handoff_stash(
    ctx: LoopRuntimeContext,
    claimed_ids: list[str],
    *,
    claimed_kinds: dict[str, str] | None = None,
) -> None:
    """Drop the clarification-answer handoff stash when new work is claimed.

    A stashed answer mints a user-confirmed follow-on only while the goal ends
    without acting on it; a claim beyond the answer-time step snapshot means
    the answer spawned work, so a later completion must not park a follow-on
    handoff for work already performed. Eval claims are assessment-only and
    never count as work spawned by the answer.
    """
    if ctx.clarification_handoff_answer is None:
        return
    snapshot = ctx.clarification_handoff_answer_step_ids or frozenset()
    kinds = claimed_kinds or {}
    new_ids = [sid for sid in claimed_ids if sid not in snapshot and kinds.get(sid) != "eval"]
    if not new_ids:
        return
    ctx.clarification_handoff_answer = None
    ctx.clarification_handoff_answer_step_ids = None
    logger.info(
        "[dispatch] claimed steps beyond the clarification-answer snapshot; dropping stale handoff stash (new=%s)",
        new_ids,
    )


async def _ensure_root_step(ctx: LoopRuntimeContext) -> str | None:
    """Create a root StepNode when the goal StepDAG is empty. Returns root id."""
    ce = ctx.ce
    goal_id = ctx.ce_goal_id
    if ce is None or not goal_id:
        return None
    goal = await _maybe_await(ce.get_goal(goal_id))
    if goal is None:
        return None
    root_id: str | None = None
    if goal.steps.nodes:
        # Prefer an existing root (no parent).
        for node in goal.steps.nodes.values():
            if node.parent_step_id is None and node.status not in (
                "superseded",
                "skipped",
            ):
                root_id = node.id
                break
        if root_id is None:
            root_id = next(iter(goal.steps.nodes))
    else:
        goal_text = resolve_execution_goal_text(ctx.loop_state)
        plan_id = allocate_plan_id()
        root_id = f"{plan_id}-01"
        root = StepNode(
            id=root_id,
            description=ROOT_STEP_TITLE,
            full_description=goal_text,
            status="pending",
            parent_step_id=None,
            plan_iteration=0,
            task_complexity=_forced_complexity(ctx) or "simple",
        )
        await _maybe_await(ce.add_step(goal_id, root))
        logger.info("[dispatch] created root step %s for goal %s", root_id, goal_id)

    await _ground_root_with_approved_plan(ctx, root_id)
    return root_id


async def _ground_root_with_approved_plan(ctx: LoopRuntimeContext, root_id: str) -> None:
    """Stamp operator-approved intake plan onto the root THREAD description."""
    from soothe.sloop.plans.grounding import (
        compose_root_full_description,
        consume_approved_plan_body_from_state,
        peek_approved_plan_from_state,
        root_already_grounded,
    )

    body, path = peek_approved_plan_from_state(ctx.loop_state)
    if not body:
        return
    ce = ctx.ce
    goal_id = ctx.ce_goal_id
    if ce is None or not goal_id:
        return
    goal = await _maybe_await(ce.get_goal(goal_id))
    if goal is None:
        return
    node = goal.steps.nodes.get(root_id)
    if node is None:
        return
    if root_already_grounded(node.full_description):
        consume_approved_plan_body_from_state(ctx.loop_state)
        return

    goal_text = (
        resolve_user_request(ctx.loop_state)
        or (node.full_description or "").strip()
        or "Execute task"
    )
    node.full_description = compose_root_full_description(
        goal_text,
        approved_plan_markdown=body,
        approved_plan_path=path,
    )
    consume_approved_plan_body_from_state(ctx.loop_state)
    logger.info(
        "[dispatch] grounded root %s with approved plan (%d chars%s)",
        root_id,
        len(body),
        f", path={path}" if path else "",
    )


class DispatchNode(LoopNode):
    """Claim ready StepDAG nodes and stage them for THREAD (execute)."""

    station = DISPATCH
    call_kind = None

    async def process(
        self,
        ctx: LoopRuntimeContext,
        state: dict[str, Any],
        messages: list,
    ) -> NodeResult:
        """Claim ready StepDAG nodes and stage them for execute dispatch."""
        from soothe.sloop.stations.execute.loop_budget import enforce_loop_budget

        terminal = await enforce_loop_budget(ctx)
        if terminal is not None:
            return NodeResult(payload={"dispatch_route": "fatal", "budget_terminal": terminal})

        # Grace budget applies once; subsequent DISPATCH waves re-check hard.
        if getattr(ctx, "recovery_valid_resume", False):
            ctx.recovery_valid_resume = False

        cfg = _decompose_cfg(ctx)
        max_waves = positive_config_int(getattr(cfg, "max_waves", 10) if cfg else 10, 10)
        wave = positive_config_int(getattr(ctx.loop_state, "iteration", 0), 0, minimum=0)
        waves_exhausted = wave >= max_waves

        await _ensure_root_step(ctx)

        ce = ctx.ce
        goal_id = ctx.ce_goal_id
        if ce is None or not goal_id:
            if waves_exhausted:
                return NodeResult(payload={"dispatch_route": "root_eval", "max_waves": True})
            # No CE: single-step fallback from goal text (tests / degraded).
            goal_text = resolve_execution_goal_text(ctx.loop_state)
            plan_id = allocate_plan_id()
            step = StepAction(
                id=f"{plan_id}-01",
                description=ROOT_STEP_TITLE,
                full_description=goal_text,
                is_dag_root=True,
                task_complexity=_forced_complexity(ctx) or "simple",
            )
            decision = AgentDecision(
                type="execute_steps",
                execution_mode="parallel",
                reasoning="Decompose dispatch fallback (no CE)",
                steps=[step],
            )
            plan_result = PlanResult(
                status="continue",
                goal_progress="none",
                assessment_reasoning="",
                plan_action="new",
                require_goal_completion=False,
                terminal_after_execute=True,
                decision=decision,
                next_action=goal_text[:300],
            )
            ctx.scratch.decision = decision
            ctx.scratch.plan_result = plan_result
            ctx.loop_state.current_decision = decision
            ctx.loop_state.plan_id = plan_id
            _drop_stale_handoff_stash(ctx, [step.id])
            return NodeResult(payload={"dispatch_route": "execute", "claimed": [step.id]})

        goal = await _maybe_await(ce.get_goal(goal_id))
        if goal is None:
            return NodeResult(payload={"dispatch_route": "fatal"})

        ready = sorted(goal.steps.ready_steps())
        if waves_exhausted:
            ready = [
                sid for sid in ready if getattr(goal.steps.nodes.get(sid), "kind", None) == "eval"
            ]
            if not ready:
                logger.warning(
                    "[dispatch] max_waves=%d reached; routing to root_eval",
                    max_waves,
                )
                return NodeResult(payload={"dispatch_route": "root_eval", "max_waves": True})

        if not ready:
            if goal.steps.tree_green():
                return NodeResult(payload={"dispatch_route": "root_eval"})
            # Active steps still running should not happen in sync graph; treat as idle.
            pending_or_active = [
                n.id
                for n in goal.steps.nodes.values()
                if n.status in ("pending", "active", "decomposed")
            ]
            if any(goal.steps.nodes[s].status == "active" for s in goal.steps.nodes):
                logger.warning("[dispatch] no ready steps but active remain; root_eval")
            if not pending_or_active or goal.steps.tree_green():
                return NodeResult(payload={"dispatch_route": "root_eval"})
            logger.info("[dispatch] no claimable ready steps; root_eval")
            return NodeResult(payload={"dispatch_route": "root_eval"})

        claimed: list[StepAction] = []
        for sid in ready:
            await _maybe_await(ce.activate_step(goal_id, sid))
            node = goal.steps.nodes[sid]
            claimed.append(_step_action_from_node(node))

        decision = AgentDecision(
            type="execute_steps",
            execution_mode="parallel",
            reasoning="Decompose DISPATCH claim set",
            steps=claimed,
        )
        # Merge into loop decision history for dependency completion across waves.
        prior = ctx.loop_state.current_decision
        if prior is not None and prior.steps:
            known = {s.id for s in prior.steps}
            merged_steps = list(prior.steps)
            for s in claimed:
                if s.id not in known:
                    merged_steps.append(s)
            decision = decision.model_copy(update={"steps": merged_steps})

        plan_result = PlanResult(
            status="continue",
            goal_progress="none",
            assessment_reasoning="",
            plan_action="new" if prior is None else "keep",
            require_goal_completion=False,
            terminal_after_execute=False,
            decision=decision,
            next_action=(claimed[0].description[:300] if claimed else ""),
        )
        ctx.scratch.decision = decision
        ctx.scratch.plan_result = plan_result
        ctx.loop_state.current_decision = decision
        if ctx.loop_state.plan_id is None and claimed:
            # Prefer plan prefix from first claimed id.
            rid = claimed[0].id
            if "-" in rid:
                ctx.loop_state.plan_id = rid.split("-", 1)[0]

        logger.info(
            "[dispatch] claimed %d step(s) for goal %s: %s",
            len(claimed),
            goal_id,
            [s.id for s in claimed],
        )
        _drop_stale_handoff_stash(
            ctx,
            [s.id for s in claimed],
            claimed_kinds={s.id: s.kind for s in claimed},
        )
        return NodeResult(
            payload={"dispatch_route": "execute", "claimed": [s.id for s in claimed]},
            events=[
                (
                    "plan_decision",
                    {
                        "iteration": ctx.loop_state.iteration,
                        "steps": [
                            {
                                "id": s.id,
                                "description": preview_step_title(s.description),
                                **(
                                    {"dependencies": list(s.dependencies)} if s.dependencies else {}
                                ),
                            }
                            for s in claimed
                        ],
                        "execution_mode": "parallel",
                        "task_complexity": _forced_complexity(ctx),
                        "total_steps": open_step_count(goal),
                        "done_steps": len(ctx.loop_state.step_results),
                    },
                )
            ],
        )

    def post(
        self,
        ctx: LoopRuntimeContext,
        state: dict[str, Any],
        result: NodeResult,
    ) -> RouteDecision:
        """Route after dispatch: terminal on budget exhaustion, else to execute."""
        payload = result.payload if isinstance(result.payload, dict) else {}
        if payload.get("budget_terminal"):
            return RouteDecision(
                kind="terminal",
                state_patch={
                    "dispatch_route": "fatal",
                    "last_outcome": str(payload["budget_terminal"]),
                },
            )
        route = str(payload.get("dispatch_route") or "execute")
        patch: dict[str, Any] = {"dispatch_route": route}
        return RouteDecision(kind="proceed", state_patch=patch)


node = DispatchNode()
