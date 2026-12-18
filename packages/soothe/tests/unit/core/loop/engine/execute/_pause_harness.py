"""Shared harness for executor clarification-pause tests.

Extracted from the duplicated copies in `test_clarification_pause_termination`
and `test_ig846_step_scoped_pause` — one `_ScriptedAgent`, one `_loop_config`,
one set of interrupt/chunk factories.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from langchain_core.messages import ToolMessage
from langgraph.types import Interrupt

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.clarification.protocol import LoopStateView
from soothe.sloop.relay.inbox import RelayInbox
from soothe.sloop.state.schemas import LoopState, StepAction


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _make_step(step_id: str = "s0", *, dependencies: list[str] | None = None) -> StepAction:
    return StepAction(
        id=step_id,
        description="Install the chart",
        expected_output="ok",
        dependencies=dependencies or [],
    )


def _loop_config(**overrides: Any) -> MagicMock:
    config = MagicMock()
    config.agent.loop.max_redispatch_per_step = 3
    config.agent.loop.max_tool_calls_per_step = 500
    config.agent.loop.tool_call_budget_by_complexity = {}
    config.agent.loop.tool_budget_scope = "per_goal"
    config.agent.loop.context_window_limit = 100_000
    config.agent.loop.execute_min_answer_chars = 50
    config.agent.loop.dispatch_idle_seconds = 60.0
    config.agent.loop.max_consecutive_empty_completions = 99
    for key, value in overrides.items():
        setattr(config.agent.loop, key, value)
    return config


def _view() -> LoopStateView:
    return LoopStateView(
        goal_id="g",
        goal_description="deploy livekit",
        user_request="deploy livekit",
        iteration=0,
        intent_classification=None,
        plan_summary=None,
        recent_step_outputs=(),
        workspace_summary=None,
        active_skills=(),
        active_mcp_servers=(),
    )


def _approval_interrupt(interrupt_id: str) -> Any:
    return Interrupt(
        value={"action_requests": [{"name": "run_command", "args": {"command": "helm upgrade"}}]},
        id=interrupt_id,
    )


def _ok_tool_chunk(call_id: str = "c1") -> tuple:
    return (
        (),
        "messages",
        (ToolMessage(content="release deployed", tool_call_id=call_id, name="run_command"), {}),
    )


def _make_state(ce: ContextEngine, *, bind_ce: bool = True) -> LoopState:
    state = LoopState(goal="g", thread_id="t", max_iterations=3)
    if not bind_ce:
        return state
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)  # noqa: SLF001
    state.bind_ce(ce, goal.id)
    return state


class _ScriptedAgent:
    """CoreAgent stand-in: one scripted stream per dispatch, optionally ending
    in a GraphInterrupt carrying a tool-approval Interrupt."""

    def __init__(self) -> None:
        self._scripts: list[tuple[list[Any], Any]] = []
        self.dispatch_count = 0
        self.inputs: list[Any] = []

    def queue(self, chunks: list[Any], *, interrupt: Any = None) -> None:
        self._scripts.append((chunks, interrupt))

    def queue_always(self, chunks: list[Any], *, interrupt: Any = None) -> None:
        """Re-queue the same script for every subsequent dispatch."""
        for _ in range(64):
            self._scripts.append((chunks, interrupt))

    def execution_astream(self, *args: Any, **_kwargs: Any) -> Any:
        self.dispatch_count += 1
        self.inputs.append(args[0] if args else None)
        chunks, interrupt = self._scripts.pop(0) if self._scripts else ([], None)

        async def _gen() -> Any:
            for c in chunks:
                yield c
            if interrupt is not None:
                from langgraph.errors import GraphInterrupt

                raise GraphInterrupt((interrupt,))

        return _gen()

    async def aget_state(self, config: Any = None) -> Any:  # noqa: ARG002
        return SimpleNamespace(interrupts=(), tasks=(), values={})

    async def execution_aget_state(self, config: Any = None) -> Any:
        return await self.aget_state(config)

    @property
    def can_read_graph_state(self) -> bool:
        return True


def _sibling_entry(inbox: RelayInbox, *, step_id: str = "SIB") -> None:
    """Pre-seed the shared inbox with another step's unanswered ticket."""
    from soothe.sloop.clarification.protocol import ClarificationRequest
    from soothe.sloop.relay.ticket import ResumeTicket

    request = ClarificationRequest(
        questions=("Sibling question?",),
        origin_node="execute",
        origin_interrupt_id="sib-1",
        loop_state=_view(),
    )
    inbox.enqueue(request, resume_ticket=ResumeTicket(step_id=step_id), step_id=step_id)
