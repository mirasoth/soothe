"""Host middleware: system-prompt guidance that converges read-only lookup activity."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ContextT, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from soothe.config.constants import (
    DEFAULT_LOOKUP_CONVERGENCE_THRESHOLD,
    DEFAULT_LOOKUP_SERIAL_WAVE_STREAK,
)
from soothe.prompts import LOOKUP_CONVERGENCE_HINT, LOOKUP_SERIAL_WAVE_HINT
from soothe.sloop.decompose import runtime as _decompose_runtime
from soothe.sloop.utils.config_keys import SOOTHE_EVAL_STEP_ID_KEY

logger = logging.getLogger(__name__)

# Read-only tools whose calls are counted as lookups.
LOOKUP_TOOLS = frozenset({"ls", "glob", "grep", "read_file"})


@dataclass(frozen=True)
class LookupTrail:
    """Read-only lookup activity since the step's user message.

    Attributes:
        lookups: Lookup calls issued in the step so far.
        settled_lookups: Lookup issued before the latest model response.
        serial_streak: Trailing model responses that each made one lookup call,
            all with the same tool.
    """

    lookups: int = 0
    settled_lookups: int = 0
    serial_streak: int = 0


def lookup_trail(messages: list[BaseMessage]) -> LookupTrail:
    """Summarize lookup calls in the model responses after the last human message."""
    start = 0
    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], HumanMessage):
            start = index + 1
            break

    # One entry per model response: (lookup call count, tool name when the
    # response made exactly one call and it was a lookup).
    waves: list[tuple[int, str | None]] = []
    for message in messages[start:]:
        if not isinstance(message, AIMessage):
            continue
        names = [
            str(call.get("name") or "")
            for call in (message.tool_calls or [])
            if isinstance(call, dict)
        ]
        lookup_names = [name for name in names if name in LOOKUP_TOOLS]
        sole = lookup_names[0] if len(names) == 1 and len(lookup_names) == 1 else None
        waves.append((len(lookup_names), sole))

    lookups = sum(count for count, _ in waves)
    streak = 0
    for index in range(len(waves) - 1, -1, -1):
        sole = waves[index][1]
        if sole is None or (index + 1 < len(waves) and waves[index + 1][1] != sole):
            break
        streak += 1
    settled = lookups - waves[-1][0] if waves else 0
    return LookupTrail(lookups=lookups, settled_lookups=settled, serial_streak=streak)


def _limit(value: Any) -> int:
    """Return a positive int threshold; anything else disables the hint."""
    return value if isinstance(value, int) and value > 0 else 0


def _limits(conf: dict[str, Any]) -> tuple[int, int]:
    """Read `(convergence_threshold, serial_wave_streak)` from `agent.loop`."""
    loop_conf: Any = None
    try:
        loop_conf = conf["soothe_config"].agent.loop
    except (AttributeError, KeyError):
        pass
    return (
        _limit(
            getattr(loop_conf, "lookup_convergence_threshold", DEFAULT_LOOKUP_CONVERGENCE_THRESHOLD)
        ),
        _limit(getattr(loop_conf, "lookup_serial_wave_streak", DEFAULT_LOOKUP_SERIAL_WAVE_STREAK)),
    )


def _with_addendum(request: ModelRequest[ContextT], addendum: str) -> ModelRequest[ContextT]:
    """Append `addendum` to the system message, keeping str and block content forms."""
    system = request.system_message
    if system is None:
        return request
    content = system.content
    if isinstance(content, str):
        return request.override(system_message=SystemMessage(content=f"{content}\n\n{addendum}"))
    if isinstance(content, list):
        return request.override(
            system_message=SystemMessage(
                content=[*content, {"type": "text", "text": f"\n\n{addendum}"}]
            )
        )
    return request


class LookupGuidanceMiddleware(AgentMiddleware):
    """Append lookup-convergence guidance to the system prompt of step threads.

    Both triggers are derived on every model call from the model's own message
    history after the step's user message, so no per-hop state is kept:

    - convergence: lookup calls have crossed a new multiple of
      `agent.loop.lookup_convergence_threshold`;
    - serial waves: the trailing `agent.loop.lookup_serial_wave_streak` model
      responses each made one lookup call with the same tool. A response that
      batches lookups, mixes tools, or changes tool ends the streak.

    Eval steps are exempt; their audit policy already limits tool use.

    Example:
        mw = LookupGuidanceMiddleware()
    """

    name = "LookupGuidanceMiddleware"

    def _augment(self, request: ModelRequest[ContextT]) -> ModelRequest[ContextT]:
        conf = _decompose_runtime.langgraph_configurable()
        if conf.get(SOOTHE_EVAL_STEP_ID_KEY):
            return request
        convergence_at, streak_at = _limits(conf)
        trail = lookup_trail(list(request.messages or []))

        hints: list[str] = []
        if convergence_at and (
            trail.lookups // convergence_at > trail.settled_lookups // convergence_at
        ):
            hints.append(LOOKUP_CONVERGENCE_HINT.format(count=trail.lookups))
        if streak_at and trail.serial_streak >= streak_at:
            hints.append(LOOKUP_SERIAL_WAVE_HINT)
        if not hints:
            return request

        logger.debug(
            "[lookup_guidance] hints=%s lookups=%d streak=%d",
            [hint.splitlines()[0] for hint in hints],
            trail.lookups,
            trail.serial_streak,
        )
        return _with_addendum(request, "\n\n".join(hints))

    def wrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], ModelResponse[ContextT]],
    ) -> ModelResponse[ContextT]:
        """Sync shim — delegates to the async path (soothe always runs async)."""
        return handler(self._augment(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[ContextT],
        handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ContextT]]],
    ) -> ModelResponse[ContextT]:
        """Append lookup guidance before the model call (production path)."""
        return await handler(self._augment(request))


__all__ = ["LOOKUP_TOOLS", "LookupGuidanceMiddleware", "LookupTrail", "lookup_trail"]
