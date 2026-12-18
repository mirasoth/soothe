"""Regression: a human clarification answer must not be dropped at coverage audit.

Loop 0ac1: the operator answered "Review more broadly", the resumed step closed
with deferred items, and the Eval finalized the goal because the answer never
became authoritative scope. These tests assert the full chain: durable channel →
eval envelope → verdict acknowledgement → continuation instead of finalize.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe.config.models import DecomposeLoopConfig, EvalLoopConfig
from soothe.context.engine import ContextEngine
from soothe.context.models import StepExecution, StepNode
from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch, LoopRuntimeContext
from soothe.sloop.stations.decompose.root_eval import RootEvalNode

_HISTORY = [
    {
        "questions": ["How should the review proceed?"],
        "answers": ["Review more broadly"],
        "source": "human",
        "confidence": None,
        "directive_ids": ["H1"],
    }
]


def _ctx(ce: ContextEngine, goal_id: str) -> LoopRuntimeContext:
    loop_state = SimpleNamespace(
        goal="review and find bug",
        goal_user_submission="review and find bug",
        iteration=0,
        max_iterations=99,
        current_decision=None,
        plan_id=None,
        step_results=[],
        routing_classification=None,
        clarification_history=_HISTORY,
    )
    strange_loop = SimpleNamespace(
        config=SimpleNamespace(
            agent=SimpleNamespace(
                loop=SimpleNamespace(
                    decompose=DecomposeLoopConfig(max_waves=10),
                    eval=EvalLoopConfig(),
                    max_step_retries=2,
                )
            )
        ),
        _fast_llm=None,
    )
    ctx = LoopRuntimeContext(
        strange_loop=strange_loop,  # type: ignore[arg-type]
        state_manager=MagicMock(),
        plan_manager=MagicMock(),
        checkpoint=SimpleNamespace(
            thread_health_metrics=SimpleNamespace(consecutive_rate_limit_errors=0)
        ),  # type: ignore[arg-type]
        goal_record=None,
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=loop_state,  # type: ignore[arg-type]
        emit=AsyncMock(),
        ce=ce,
        ce_goal_id=goal_id,
        scratch=LoopPhaseScratch(),
    )
    ctx.interaction_mode = None  # type: ignore[method-assign]
    return ctx


async def _goal_with_eval(ce: ContextEngine, verdict: dict) -> str:
    goal = await ce.create_goal("review and find bug", loop_id="L1")
    await ce.add_steps(
        goal.id,
        [
            StepNode(id="S1", description="review", status="completed"),
            StepNode(
                id="IZE-EVAL",
                description="Evaluate user-goal coverage",
                status="completed",
                kind="eval",
                plan_iteration=1,
                execution=StepExecution(
                    outcome={"coverage_verdict": verdict, "evidence_fingerprint": "old"}
                ),
            ),
        ],
    )
    return goal.id


@pytest.mark.asyncio
async def test_unacknowledged_directive_forces_reenvelope() -> None:
    """A complete=true verdict ignoring the human answer must not finalize."""
    ce = ContextEngine()
    goal_id = await _goal_with_eval(ce, {"complete": True, "reasoning": "review done"})
    ctx = _ctx(ce, goal_id)

    result = await RootEvalNode()(ctx, {"clarification_history": _HISTORY})

    assert result["root_eval_route"] == "dispatch"
    refreshed = await ce.get_goal(goal_id)
    assert refreshed is not None
    eval_nodes = [n for n in refreshed.steps.nodes.values() if n.kind == "eval"]
    assert len(eval_nodes) == 2
    assert "[H1]" in (eval_nodes[-1].full_description or "")
    assert "Review more broadly" in (eval_nodes[-1].full_description or "")


@pytest.mark.asyncio
async def test_acknowledged_directive_finalizes() -> None:
    """A verdict that accounts for the directive may close the goal."""
    ce = ContextEngine()
    goal_id = await _goal_with_eval(
        ce,
        {"complete": True, "acknowledged_human_directives": ["H1"]},
    )
    ctx = _ctx(ce, goal_id)

    result = await RootEvalNode()(ctx, {"clarification_history": _HISTORY})

    assert result["root_eval_route"] == "finalize"
