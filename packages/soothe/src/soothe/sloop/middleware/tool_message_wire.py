"""Keep model-call message lists valid for strict OpenAI-compatible providers.

Inline gates strip a tool call from the last `AIMessage` and still append a
`ToolMessage` carrying that id. Folding those unpaired entries into human
text at the model-call boundary leaves graph state and display history intact.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ContextT, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage


def _tool_call_ids(message: AIMessage) -> set[str]:
    """Return the ids of a message's tool calls."""
    calls = (*message.tool_calls, *getattr(message, "invalid_tool_calls", ()))
    return {str(call["id"]) for call in calls if call.get("id")}


def legalize_tool_messages(messages: list[AnyMessage]) -> list[AnyMessage]:
    """Fold `ToolMessage` entries with no pending matching tool call into user text."""
    out: list[AnyMessage] = []
    pending: set[str] = set()
    changed = False
    for message in messages:
        if isinstance(message, AIMessage):
            pending = _tool_call_ids(message)
            out.append(message)
            continue
        if isinstance(message, ToolMessage):
            call_id = message.tool_call_id
            if call_id and call_id in pending:
                pending.discard(call_id)
                out.append(message)
            else:
                out.append(HumanMessage(content=message.content))
                changed = True
            continue
        # A tool response must follow the assistant turn that dispatched it.
        pending.clear()
        out.append(message)
    return out if changed else messages


class OrphanToolMessageMiddleware(AgentMiddleware):
    """Fold unpaired tool messages before every model call."""

    def wrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], ModelResponse[ContextT]],
    ) -> ModelResponse[ContextT]:
        """Sync shim — soothe runs the async path."""
        return handler(self._legalize(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ContextT]]],
    ) -> ModelResponse[ContextT]:
        """Fold unpaired tool messages in the outgoing request."""
        return await handler(self._legalize(request))

    @staticmethod
    def _legalize(request: ModelRequest[ContextT]) -> ModelRequest[ContextT]:
        messages = legalize_tool_messages(request.messages)
        return request if messages is request.messages else request.override(messages=messages)


__all__ = ["OrphanToolMessageMiddleware", "legalize_tool_messages"]
