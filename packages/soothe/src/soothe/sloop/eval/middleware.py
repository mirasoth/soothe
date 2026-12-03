"""Coverage-audit policy for StrangeLoop Eval steps."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware.types import (
    AgentMiddleware,
    ContextT,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)

from soothe.prompts import EVAL_POLICY_SYSTEM_ADDENDUM
from soothe.sloop.decompose import runtime as _decompose_runtime
from soothe.sloop.eval.verdict_tool import build_coverage_verdict_tool
from soothe.sloop.utils.config_keys import SOOTHE_EVAL_STEP_ID_KEY

logger = logging.getLogger(__name__)

_COVERAGE_VERDICT_TOOL = build_coverage_verdict_tool()


def _tool_name(tool: Any) -> str:
    name = getattr(tool, "name", None)
    if name is None and isinstance(tool, dict):
        name = tool.get("name")
    return str(name or "")


def _strip_decompose_tool(tools: list[Any]) -> list[Any]:
    return [t for t in tools if _tool_name(t) != "decompose_task"]


def _append_system_addendum(request: ModelRequest[ContextT]) -> ModelRequest[ContextT]:
    system = request.system_message
    if system is None or not hasattr(system, "content"):
        return request
    content = system.content
    from langchain_core.messages import SystemMessage

    if isinstance(content, str):
        if EVAL_POLICY_SYSTEM_ADDENDUM in content:
            return request
        return request.override(
            system_message=SystemMessage(content=f"{content}\n\n{EVAL_POLICY_SYSTEM_ADDENDUM}")
        )
    if isinstance(content, list):
        return request.override(
            system_message=SystemMessage(
                content=[
                    *content,
                    {"type": "text", "text": f"\n\n{EVAL_POLICY_SYSTEM_ADDENDUM}"},
                ]
            )
        )
    return request


class EvalStepMiddleware(AgentMiddleware):
    """Coverage-audit policy for Eval steps.

    Keeps the full tool surface so the auditor can run a decisive verification
    command when coverage cannot be confirmed from step history alone. The
    coverage-audit system addendum anchors the thread's role: assess quickly,
    run at most one decisive verification, then emit a binding structured
    verdict via the `coverage_verdict` tool rather than performing work inline
    or writing a prose verdict.

    Eval steps are pinned to the **generation** model role (the stronger
    model) instead of the **orchestration** (fast) model. The fast model at
    hop 0 is unreliable for the `coverage_verdict` tool call — it tends to
    produce prose verdicts instead of structured tool calls, which forces an
    unnecessary re-audit cycle (loop fc4b: RGW-EVAL produced prose, triggering
    a second eval step). Pinning to the generation model ensures the LLM
    reliably calls `coverage_verdict` on the first hop.
    """

    tools = [_COVERAGE_VERDICT_TOOL]

    def __init__(self, config: Any | None = None) -> None:
        """Bind the soothe config for generation-model resolution.

        Args:
            config: `SootheConfig` carrying ``agent.runtime.role_routing``.
                When ``None`` (tests, standalone runs), no model override is
                applied and the request model is passed through unchanged.
        """
        super().__init__()
        self._config = config
        self._eval_model: Any | None = None

    def _resolve_eval_model(self) -> Any | None:
        """Resolve the generation model for eval steps.

        Returns the generation-role chat model when role routing is enabled,
        so eval steps bypass the fast orchestration model. Returns ``None``
        when role routing is disabled (model is already the default), the
        config is missing, or the model cannot be constructed — in which case
        the request model is left unchanged.

        The stream-router overlay is respected: when active, the model is
        created fresh per call (same pattern as ``RoleRoutingMiddleware``).
        """
        if self._config is None:
            return None
        try:
            routing = self._config.agent.runtime.role_routing
            if not getattr(routing, "enabled", False):
                return None
            role = routing.generation_model_role
        except AttributeError:
            return None
        try:
            from soothe_nano.utils.runtime import get_stream_router_profile

            if get_stream_router_profile():
                return self._config.create_chat_model(role)
        except Exception:
            pass
        if self._eval_model is None:
            try:
                self._eval_model = self._config.create_chat_model(role)
            except Exception:
                logger.debug("[eval_middleware] generation model creation failed", exc_info=True)
                return None
        return self._eval_model

    def modify_request(self, request: ModelRequest[ContextT]) -> ModelRequest[ContextT]:
        """Inject `coverage_verdict` on Eval threads; strip it elsewhere."""
        configurable = _decompose_runtime.langgraph_configurable()
        is_eval = bool(configurable.get(SOOTHE_EVAL_STEP_ID_KEY))
        tools = list(request.tools or [])
        names = {_tool_name(tool) for tool in tools}
        if not is_eval:
            # coverage_verdict is Eval-only; strip any stray instance so action
            # threads cannot emit a coverage verdict.
            if "coverage_verdict" in names:
                tools = [t for t in tools if _tool_name(t) != "coverage_verdict"]
                return request.override(tools=tools)
            return request
        # decompose_task is subsumed by coverage_verdict on Eval threads; strip
        # any stray instance so the LLM has a single continuation surface.
        if "decompose_task" in names:
            tools = _strip_decompose_tool(tools)
        if "coverage_verdict" not in {_tool_name(tool) for tool in tools}:
            tools.append(_COVERAGE_VERDICT_TOOL)
        request = (
            request.override(tools=tools) if len(tools) != len(request.tools or []) else request
        )
        request = _append_system_addendum(request)
        eval_model = self._resolve_eval_model()
        if eval_model is not None:
            request = request.override(model=eval_model)
        return request

    def wrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        """Synchronously apply modify_request then call the handler."""
        return handler(self.modify_request(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        """Asynchronously apply modify_request then await the handler."""
        return await handler(self.modify_request(request))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        """All tools are permitted on Eval threads — but the prompt policy
        constrains usage to at most one decisive verification command."""
        return await handler(request)


__all__ = ["EvalStepMiddleware"]
