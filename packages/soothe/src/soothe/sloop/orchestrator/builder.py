"""Compile the Strange Loop LangGraph."""

from __future__ import annotations

import logging
from typing import Any

from langgraph.graph import END, START, StateGraph

from soothe.sloop.stations.completion.finalize import node_goal_completion
from soothe.sloop.stations.decompose.dispatch import node as dispatch_node
from soothe.sloop.stations.decompose.reconcile_node import node as reconcile_node
from soothe.sloop.stations.decompose.root_eval import node as root_eval_node
from soothe.sloop.stations.execute.execute import node_execute
from soothe.sloop.stations.execute.record_progress import node_record_iteration
from soothe.sloop.stations.preprocess.enter_loop import node_init_or_resume
from soothe.sloop.stations.sidecars.await_user import node_await_clarification
from soothe.sloop.stations.sidecars.delegate import node_invoke_wired_subagent

from .checkpoint import core_agent_checkpointer
from .node_base import wrap_node
from .routing import (
    route_after_clarification,
    route_after_dispatch,
    route_after_enter,
    route_after_execute,
    route_after_plan_review,
    route_after_reconcile,
    route_after_record_iteration,
    route_after_root_eval,
    route_after_wired_subagent,
)
from .runtime_context import LoopRuntimeContext
from .stations import (
    AWAIT_USER,
    DELEGATE,
    DISPATCH,
    ENTER_LOOP,
    EXECUTE,
    FINALIZE,
    PLAN_REVIEW,
    RECONCILE,
    RECORD_PROGRESS,
    ROOT_EVAL,
    LoopGraphState,
)

logger = logging.getLogger(__name__)


def _is_real_checkpointer(obj: Any) -> bool:
    """`LangGraph.compile` only accepts `BaseCheckpointSaver` instances or
    the bool/None sentinels — defensively reject mocks / duck-typed values so
    unit tests that hand CoreAgent an `AsyncMock` keep working.
    """
    if obj is None:
        return False
    try:
        from langgraph.checkpoint.base import BaseCheckpointSaver
    except Exception:  # noqa: BLE001
        return False
    return isinstance(obj, BaseCheckpointSaver)


def _validated_breakpoints(names: list[str], graph_nodes: set[str]) -> list[str]:
    """Filter configured breakpoint station names to known graph nodes."""
    valid = [name for name in names if name in graph_nodes]
    dropped = [name for name in names if name not in graph_nodes]
    if dropped:
        logger.warning(
            "[orchestrator] Dropping unknown static breakpoint stations: %s (known: %s)",
            sorted(dropped),
            sorted(graph_nodes),
        )
    return valid


def _static_breakpoint_flags(ctx: LoopRuntimeContext, graph_nodes: set[str]) -> dict[str, Any]:
    """Read `agent.loop.debug` breakpoint config, validated against graph nodes."""
    debug_cfg = getattr(getattr(ctx.strange_loop.config.agent, "loop", None), "debug", None)
    if debug_cfg is None or not debug_cfg.is_active():
        return {}
    return {
        "interrupt_before": _validated_breakpoints(debug_cfg.interrupt_before, graph_nodes),
        "interrupt_after": _validated_breakpoints(debug_cfg.interrupt_after, graph_nodes),
    }


def build_strange_loop_graph(ctx: LoopRuntimeContext):
    """Build and compile the Loop orchestrator graph.

    The compiled graph is given the same checkpointer the CoreAgent uses.
    Without a checkpointer LangGraph's `interrupt(...)` cannot persist
    across `ainvoke` calls, so a clarification suspended in
    `await_user` could never be resumed via `Command(resume=...)`
    on the next user input — the user's text would be classified as a new
    goal and the prior interrupt would dangle.
    """

    async def _run_node(fn: Any, state: dict[str, Any]) -> dict[str, Any]:
        """Run a station and flush any CE status it deferred."""
        result = await fn(state)
        if ctx.ce is not None:
            await ctx.ce.save_if_dirty()
        return result

    async def enter_loop(state: dict[str, Any]) -> dict[str, Any]:
        """Initialize or resume the loop from persisted checkpoint state."""
        return await _run_node(lambda s: node_init_or_resume(ctx, s), state)

    async def delegate(state: dict[str, Any]) -> dict[str, Any]:
        """Invoke a wired intake-only subagent for delegated work."""
        return await _run_node(lambda s: node_invoke_wired_subagent(ctx, s), state)

    async def finalize(state: dict[str, Any]) -> dict[str, Any]:
        """Synthesize goal completion output and emit terminal events."""
        return await _run_node(lambda s: node_goal_completion(ctx, s), state)

    async def execute(state: dict[str, Any]) -> dict[str, Any]:
        """Run the execute-step graph (reason → act → assess per step)."""
        return await _run_node(lambda s: node_execute(ctx, s), state)

    async def record_progress(state: dict[str, Any]) -> dict[str, Any]:
        """Record iteration progress and emit rail events."""
        return await _run_node(lambda s: node_record_iteration(ctx, s), state)

    async def await_user(state: dict[str, Any]) -> dict[str, Any]:
        """Park the loop awaiting out-of-band clarification answers."""
        return await _run_node(lambda s: node_await_clarification(ctx, s), state)

    async def plan_review(state: dict[str, Any]) -> dict[str, Any]:
        """Review and refine a proposed plan in plan mode."""
        from soothe.sloop.plans.plan_mode_review import node_plan_review

        return await _run_node(lambda s: node_plan_review(ctx, s), state)

    async def dispatch(state: dict[str, Any]) -> dict[str, Any]:
        return await _run_node(wrap_node(DISPATCH, dispatch_node, ctx), state)

    async def reconcile(state: dict[str, Any]) -> dict[str, Any]:
        return await _run_node(wrap_node(RECONCILE, reconcile_node, ctx), state)

    async def root_eval(state: dict[str, Any]) -> dict[str, Any]:
        return await _run_node(wrap_node(ROOT_EVAL, root_eval_node, ctx), state)

    graph = StateGraph(LoopGraphState)
    graph.add_node(ENTER_LOOP, enter_loop)
    graph.add_node(DELEGATE, delegate)
    graph.add_node(DISPATCH, dispatch)
    graph.add_node(EXECUTE, execute)
    graph.add_node(RECORD_PROGRESS, record_progress)
    graph.add_node(RECONCILE, reconcile)
    graph.add_node(ROOT_EVAL, root_eval)
    graph.add_node(FINALIZE, finalize)
    graph.add_node(AWAIT_USER, await_user)
    graph.add_node(PLAN_REVIEW, plan_review)

    graph.add_edge(START, ENTER_LOOP)
    graph.add_conditional_edges(
        ENTER_LOOP,
        route_after_enter,
        {
            DISPATCH: DISPATCH,
            DELEGATE: DELEGATE,
        },
    )
    graph.add_conditional_edges(
        DELEGATE,
        route_after_wired_subagent,
        {
            FINALIZE: FINALIZE,
            AWAIT_USER: AWAIT_USER,
            DISPATCH: DISPATCH,
            END: END,
        },
    )
    graph.add_conditional_edges(
        DISPATCH,
        route_after_dispatch,
        {
            EXECUTE: EXECUTE,
            ROOT_EVAL: ROOT_EVAL,
            END: END,
        },
    )
    graph.add_conditional_edges(
        EXECUTE,
        route_after_execute,
        {
            RECORD_PROGRESS: RECORD_PROGRESS,
            AWAIT_USER: AWAIT_USER,
            FINALIZE: FINALIZE,
        },
    )
    graph.add_conditional_edges(
        RECORD_PROGRESS,
        route_after_record_iteration,
        {
            RECONCILE: RECONCILE,
            FINALIZE: FINALIZE,
        },
    )
    graph.add_conditional_edges(
        RECONCILE,
        route_after_reconcile,
        {
            DISPATCH: DISPATCH,
            ROOT_EVAL: ROOT_EVAL,
        },
    )
    graph.add_conditional_edges(
        ROOT_EVAL,
        route_after_root_eval,
        {
            FINALIZE: FINALIZE,
            PLAN_REVIEW: PLAN_REVIEW,
            DISPATCH: DISPATCH,
        },
    )
    # Plan review → FINALIZE (approve/reject), AWAIT_USER (fresh review or
    # refinement), or END (defensive fallback).
    graph.add_conditional_edges(
        PLAN_REVIEW,
        route_after_plan_review,
        {
            FINALIZE: FINALIZE,
            AWAIT_USER: AWAIT_USER,
            END: END,
        },
    )
    graph.add_edge(FINALIZE, END)
    graph.add_conditional_edges(
        AWAIT_USER,
        route_after_clarification,
        {
            EXECUTE: EXECUTE,
            DISPATCH: DISPATCH,
            DELEGATE: DELEGATE,
            PLAN_REVIEW: PLAN_REVIEW,
            FINALIZE: FINALIZE,
            END: END,
        },
    )

    checkpointer = core_agent_checkpointer(ctx.strange_loop)
    if _is_real_checkpointer(checkpointer):
        bp_flags = _static_breakpoint_flags(ctx, set(graph.nodes))
        return graph.compile(checkpointer=checkpointer, **bp_flags)
    logger.warning(
        "[orchestrator] Compiling StrangeLoop graph without checkpointer; "
        "clarification interrupts will not resume across turns"
    )
    return graph.compile()
