"""Max-waves continuation after a clarification resume.

A clarification park persists the iteration cursor in
``execution_checkpoint["iteration"]``; the resume restores it into
``LoopState.iteration``, which DISPATCH and ROOT_EVAL both use as the wave
counter. The cap must be evaluated against that restored cursor: at the cap
the loop continues via a coverage Eval (the only step kind DISPATCH still
claims), and never spins ROOT_EVAL ↔ DISPATCH.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe.config.models import DecomposeLoopConfig, EvalLoopConfig
from soothe.context.engine import ContextEngine
from soothe.context.models import StepNode
from soothe.sloop.orchestrator.runtime_context import (
    LoopPhaseScratch,
    LoopRuntimeContext,
)
from soothe.sloop.state.schemas import LoopState
from soothe.sloop.stations.decompose.dispatch import DispatchNode
from soothe.sloop.stations.decompose.root_eval import RootEvalNode


def _ctx_with_ce(
    ce: ContextEngine,
    goal_id: str,
    *,
    iteration: int,
    max_waves: int = 10,
) -> LoopRuntimeContext:
    """Build a resume-turn context whose iteration is the restored cursor."""
    loop_state = LoopState(
        goal="deploy service stack",
        thread_id="thread-1",
        iteration=iteration,
        max_iterations=99,
    )
    loop_state.bind_ce(ce, goal_id)
    strange_loop = SimpleNamespace(
        config=SimpleNamespace(
            agent=SimpleNamespace(
                loop=SimpleNamespace(
                    decompose=DecomposeLoopConfig(max_waves=max_waves),
                    eval=EvalLoopConfig(),
                    max_step_retries=2,
                )
            )
        ),
        _fast_llm=None,
    )
    checkpoint = SimpleNamespace(
        thread_health_metrics=SimpleNamespace(consecutive_rate_limit_errors=0),
    )
    return LoopRuntimeContext(
        strange_loop=strange_loop,  # type: ignore[arg-type]
        state_manager=MagicMock(),
        plan_manager=MagicMock(),
        checkpoint=checkpoint,  # type: ignore[arg-type]
        goal_record=None,
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=loop_state,
        emit=AsyncMock(),
        ce=ce,
        ce_goal_id=goal_id,
        scratch=LoopPhaseScratch(),
    )


async def _goal_with_unfinished_action(ce: ContextEngine):
    """Create a goal with one still-pending action step (parked wave left it)."""
    goal = await ce.create_goal("deploy service stack", loop_id="L1")
    await ce.add_step(
        goal.id,
        StepNode(id="ROOT", description="deploy", status="pending"),
    )
    return goal


@pytest.mark.asyncio
async def test_clarification_resume_at_max_waves_continues_via_eval() -> None:
    """Restored cursor == max_waves: ROOT_EVAL inserts a coverage Eval instead
    of bouncing to DISPATCH, and DISPATCH claims only that eval step."""
    ce = ContextEngine()
    goal = await _goal_with_unfinished_action(ce)
    ctx = _ctx_with_ce(ce, goal.id, iteration=10, max_waves=10)

    root_result = await RootEvalNode()(ctx, {})
    assert root_result["root_eval_route"] == "dispatch"

    dispatch_result = await DispatchNode()(ctx, {})
    assert dispatch_result["dispatch_route"] == "execute"
    assert ctx.scratch.decision is not None
    claimed = ctx.scratch.decision.steps
    assert [s.id for s in claimed] != ["ROOT"]
    assert len(claimed) == 1
    refreshed = await ce.get_goal(goal.id)
    assert refreshed is not None
    assert refreshed.steps.nodes[claimed[0].id].kind == "eval"
    assert refreshed.steps.nodes[claimed[0].id].status == "active"
    assert refreshed.steps.nodes["ROOT"].status == "pending"
    claimed = await ce.get_goal(goal.id)
    assert claimed is not None
    claim_ids = {s.id for s in ctx.scratch.decision.steps}
    assert all(claimed.steps.nodes[sid].kind == "eval" for sid in claim_ids)
    assert all(claimed.steps.nodes[sid].status == "active" for sid in claim_ids)


@pytest.mark.asyncio
async def test_clarification_resume_below_max_waves_continues_dispatch() -> None:
    """Restored cursor below the cap: the unfinished action step is claimed
    normally — the clarification resume did not consume an extra wave."""
    ce = ContextEngine()
    goal = await _goal_with_unfinished_action(ce)
    ctx = _ctx_with_ce(ce, goal.id, iteration=9, max_waves=10)

    result = await DispatchNode()(ctx, {})
    assert result["dispatch_route"] == "execute"
    assert ctx.scratch.decision is not None
    assert [s.id for s in ctx.scratch.decision.steps] == ["ROOT"]


@pytest.mark.asyncio
async def test_clarification_resume_at_max_waves_routes_to_root_eval_when_no_eval() -> None:
    """With no eval step to claim, DISPATCH routes to ROOT_EVAL (which then
    inserts the Eval) rather than claiming the capped action step."""
    ce = ContextEngine()
    goal = await _goal_with_unfinished_action(ce)
    ctx = _ctx_with_ce(ce, goal.id, iteration=10, max_waves=10)

    result = await DispatchNode()(ctx, {})
    assert result["dispatch_route"] == "root_eval"
    refreshed = await ce.get_goal(goal.id)
    assert refreshed is not None
    assert refreshed.steps.nodes["ROOT"].status == "pending"
