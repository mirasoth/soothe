"""StrangeLoop runner mixin."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, Final

from soothe_nano.core.subagent_wire import is_curated_subagent_wire_event_type
from soothe_nano.wire.stream_tool_wire import STREAM_TOOL_CALL_UPDATE

from soothe.config.constants import DEFAULT_MAX_ITERATIONS
from soothe.events import (
    ERROR,
    LLM_CALL_BOUNDARY,
    StrangeLoopCompletedEvent,
    StrangeLoopPlanDecisionEvent,
    StrangeLoopPlanPhaseStatusEvent,
    StrangeLoopStartedEvent,
    StrangeLoopStepCompletedEvent,
    StrangeLoopStepQueuedEvent,
    StrangeLoopStepRetryEvent,
    StrangeLoopStepStartedEvent,
    WiredSubagentCancelledEvent,
    WiredSubagentCompletedEvent,
    WiredSubagentFailedEvent,
    WiredSubagentStartedEvent,
    custom_event,
)
from soothe.events.catalog import (
    CLARIFICATION_ANSWERED,
    CLARIFICATION_DEFERRED,
    CLARIFICATION_REQUESTED,
)
from soothe.events.visibility import is_custom_stream_payload_client_visible
from soothe.runner._runner_shared import StreamChunk
from soothe.sloop.clarification.events import (
    ClarificationAnsweredEvent,
    ClarificationDeferredEvent,
    ClarificationRequestedEvent,
)
from soothe.sloop.engine.execute.graph_interrupt import (
    STEP_DISPATCH_RETRY_EVENT,
    STEP_HEARTBEAT_EVENT,
)
from soothe.sloop.utils.events import LoopAgentReasonEvent
from soothe.sloop.utils.messages import (
    assistant_phase,
    loop_assistant_messages_chunk,
)
from soothe.sloop.utils.plan_action_text import resolve_plan_action_text
from soothe.sloop.utils.routing_scope import build_routing_classification, parse_intake_scope
from soothe.sloop.utils.step_title import preview_step_title, step_title_with_goal
from soothe.sloop.utils.token_usage_breakdown import TokenUsageAccumulator
from soothe.utils.messages import extract_text_from_message_content

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

logger = logging.getLogger(__name__)

_AGENTIC_FINAL_STDOUT_CAP = 50_000

_STREAM_CHUNK_LEN = 3
_MSG_PAIR_LEN = 2

#: Sentinel for "the checkpoint carries no usable interaction_mode channel"
#: (RFC-LOOP-031 D1) — distinct from the valid persisted value ``None``
#: (an agent-mode goal).
_NO_PERSISTED_MODE: Final = object()

# Loop status liveness heartbeat: tick `updated_at` every N seconds while the
# loop is in flight, so periodic reconciliation can trust the timestamp.
_LOOP_HEARTBEAT_INTERVAL_S = 30.0


class _LoopHeartbeatHandle:
    """Manages a background task that ticks `updated_at` for a running loop."""

    __slots__ = ("_task",)

    def __init__(self, task: asyncio.Task[None] | None) -> None:
        """Store the heartbeat task to be cancelled on `stop()`."""
        self._task = task

    async def stop(self) -> None:
        """Cancel the heartbeat task and release persistence resources. Idempotent."""
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _follow_on_wire(follow_on: Any) -> dict[str, Any] | None:
    """Serialize a scratch ``FollowOn`` handoff onto the ``completed`` wire event.

    Accepts a ``FollowOn`` model (plan-mode approve producer) and returns its
    JSON-safe dict form; ``None``/unset values pass through as ``None``.
    """
    dump = getattr(follow_on, "model_dump", None)
    if callable(dump):
        return dump(mode="json")  # type: ignore[no-any-return]
    if isinstance(follow_on, dict):
        return dict(follow_on)
    return None


def _start_loop_heartbeat(config: Any, loop_id: str) -> _LoopHeartbeatHandle:
    """Spawn a background task that ticks `updated_at` for `loop_id`.

    Returns an opaque handle whose `stop()` cancels the task and releases the
    persistence manager. Failure to start the heartbeat is non-fatal — returns
    a handle whose `stop()` is a no-op so the calling site can stay simple.
    """

    async def _tick() -> None:
        pm = None
        try:
            from soothe.sloop.checkpoints.manager import (
                StrangeLoopCheckpointPersistenceManager,
            )

            while True:
                await asyncio.sleep(_LOOP_HEARTBEAT_INTERVAL_S)
                if pm is None:
                    # Retry initialization inside the tick loop: a transient
                    # startup failure (shared pool not open yet) must disable
                    # the heartbeat only until the next tick, not forever —
                    # a permanently stale `updated_at` makes the reconciler
                    # demote or purge a live loop.
                    try:
                        pm = await StrangeLoopCheckpointPersistenceManager.for_shared_checkpoint_pool(
                            config
                        )
                    except Exception:
                        logger.warning(
                            "Loop heartbeat unavailable for %s; persistence "
                            "manager init failed (will retry)",
                            loop_id,
                            exc_info=True,
                        )
                        continue
                try:
                    await pm.heartbeat_loop(loop_id)
                except Exception:
                    logger.debug("Loop heartbeat tick failed for %s", loop_id, exc_info=True)
        except asyncio.CancelledError:
            raise
        finally:
            if pm is not None:
                await pm.close()

    try:
        task = asyncio.create_task(_tick(), name=f"loop-heartbeat:{loop_id}")
    except RuntimeError:
        # Not running inside an asyncio loop (rare in this code path).
        return _LoopHeartbeatHandle(task=None)
    return _LoopHeartbeatHandle(task=task)


async def _touch_loop_after_interrupt(config: Any, loop_id: str) -> None:
    """Mark loop idle and bump freshness after cancel so /resume stays accurate.

    Cancel paths often flush the in-memory checkpoint while `status` is still
    `running`; without an explicit idle write, status reconciliation can leave
    the loop stuck `running` for minutes with no active worker.
    """
    try:
        from soothe.sloop.checkpoints.manager import (
            StrangeLoopCheckpointPersistenceManager,
        )

        pm = await StrangeLoopCheckpointPersistenceManager.for_shared_checkpoint_pool(config)
        try:
            await pm.update_loop_metadata(loop_id, status="idle")
            await pm.heartbeat_loop(loop_id)
        finally:
            await pm.close()
    except Exception:
        logger.debug("Loop interrupt touch failed for %s", loop_id, exc_info=True)


async def _mark_interrupted_goal_ledger(config: Any, loop_id: str) -> None:
    """Best-effort `goal_interrupted` ledger marker after a cancelled run.

    Hard client disconnects land in the runner cancel `finally` without the
    daemon cancel path; write the CE ledger marker so the next goal can bound
    partial work. Swallows all errors.
    """
    try:
        from soothe.context.goal_interrupt_persistence import (
            mark_cancelled_goal_interrupted,
        )

        await mark_cancelled_goal_interrupted(config, loop_id, reason="cancelled")
    except Exception:
        logger.debug("Interrupted-goal ledger marker failed for %s", loop_id, exc_info=True)


async def _drain_workspace_shells_on_cancel(workspace: str | None) -> None:
    """Best-effort kill of in-flight `run_command` / `run_background` on cancel."""
    ws = str(workspace or "").strip()
    if not ws:
        return
    try:
        from soothe.runner.shell_drain import drain_goal_runtime

        reaped = await asyncio.to_thread(drain_goal_runtime, ws)
        if reaped:
            logger.info(
                "Drained %d shell process group(s) after cancel (workspace=%s)",
                reaped,
                ws,
            )
    except Exception:
        logger.warning(
            "Failed to drain shell processes after cancel (workspace=%s)",
            ws,
            exc_info=True,
        )


async def _gc_workspace_shell_markers(workspace: str | None) -> None:
    """Best-effort unlink of stale `run_background` markers when a goal ends."""
    ws = str(workspace or "").strip()
    if not ws:
        return
    try:
        from soothe.runner.shell_drain import gc_goal_runtime_markers

        removed = await asyncio.to_thread(gc_goal_runtime_markers, ws)
        if removed:
            logger.info(
                "GC removed %d stale spawn marker(s) at goal end (workspace=%s)", removed, ws
            )
    except Exception:
        logger.warning("Failed to GC spawn markers at goal end (workspace=%s)", ws, exc_info=True)


async def _clear_relay_state_on_cancel(loop_agent: Any, config: Any, loop_id: str) -> None:
    """Best-effort clear of the ``relay_state`` graph channel on goal cancel.

    The relay inbox may hold stale clarification interrupts captured by the
    cancelled goal. Without clearing, the next goal hydrates these stale
    entries from the LangGraph checkpoint and the circuit breaker trips on
    rapid empty re-dispatches. Writes an empty ``relay_state`` to the
    checkpoint so the new goal starts with a clean inbox.
    """
    try:
        from soothe.sloop.orchestrator.checkpoint import core_agent_checkpointer

        checkpointer = core_agent_checkpointer(loop_agent)
        if checkpointer is None:
            logger.debug(
                "[cancel] no checkpointer on loop_agent; skipping relay_state clear (loop=%s)",
                loop_id,
            )
            return

        thread_id = getattr(getattr(loop_agent, "core_agent", None), "thread_id", None)
        if not thread_id:
            logger.debug(
                "[cancel] no thread_id on core_agent; skipping relay_state clear (loop=%s)",
                loop_id,
            )
            return

        # Read the current checkpoint, overwrite relay_state with empty, and save.
        config_dict = {"configurable": {"thread_id": thread_id}}
        snapshot = await checkpointer.aget(config_dict)
        if snapshot is None:
            logger.debug(
                "[cancel] no checkpoint snapshot to clear relay_state (loop=%s thread=%s)",
                loop_id,
                thread_id[:16],
            )
            return

        import copy

        new_checkpoint = copy.deepcopy(snapshot)
        channel_values = new_checkpoint.get("channel_values", {})
        if "relay_state" in channel_values:
            channel_values["relay_state"] = {}
        else:
            # Nothing to clear — no relay_state in the checkpoint.
            logger.debug(
                "[cancel] relay_state absent in checkpoint; nothing to clear (loop=%s)",
                loop_id,
            )
            return

        await checkpointer.aput(config_dict, new_checkpoint)
        logger.info(
            "[cancel] cleared relay_state in checkpoint (loop=%s thread=%s)",
            loop_id,
            thread_id[:16],
        )
    except Exception:
        logger.debug(
            "Failed to clear relay_state on cancel (loop=%s)",
            loop_id,
            exc_info=True,
        )


def _is_tool_stream_chunk(chunk: object) -> bool:
    """Return True if chunk is a `messages`-mode LangGraph chunk carrying a tool result.

    Tool rows must reach the WebSocket so the CLI can render
    `on_tool_call` / `on_tool_result`.

    Args:
        chunk: Deepagents stream chunk `(namespace, mode, data)`.

    Returns:
        True only for `ToolMessage` payloads (object or serialized dict).
    """
    if not isinstance(chunk, tuple) or len(chunk) != _STREAM_CHUNK_LEN:
        return False
    _namespace, mode, data = chunk
    if mode != "messages":
        return False
    if not isinstance(data, (list, tuple)) or len(data) < _MSG_PAIR_LEN:
        return False
    msg = data[0]
    from langchain_core.messages import ToolMessage

    if isinstance(msg, ToolMessage):
        return True
    if isinstance(msg, dict):
        raw = msg.get("type")
        if raw in ("tool", "ToolMessage"):
            return True
        return isinstance(raw, str) and raw.endswith("ToolMessage")
    return False


def _dict_block_is_tool_invocation(block: dict[str, Any]) -> bool:
    """True if a content / content_blocks item describes a tool call."""
    t = block.get("type")
    if t in ("tool_call", "tool_call_chunk", "tool_use"):
        return True
    if t == "non_standard" and isinstance(block.get("value"), dict):
        inner_t = block["value"].get("type")
        return inner_t in ("tool_use", "tool_call", "tool_call_chunk")
    return False


def _message_has_tool_invocation_metadata(msg: object) -> bool:
    """True when an AI message carries tool-call ids/args (not plain assistant text only)."""
    from langchain_core.messages import AIMessage, AIMessageChunk

    if isinstance(msg, (AIMessage, AIMessageChunk)):
        tc = getattr(msg, "tool_calls", None)
        if isinstance(tc, list) and len(tc) > 0:
            return True
        tcc = getattr(msg, "tool_call_chunks", None)
        if isinstance(tcc, list) and len(tcc) > 0:
            return True
        for field in ("content_blocks", "content"):
            raw = getattr(msg, field, None)
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and _dict_block_is_tool_invocation(item):
                        return True
        return False

    if isinstance(msg, dict):
        raw_type = msg.get("type")
        if not isinstance(raw_type, str):
            return False
        if raw_type not in ("ai", "AIMessage", "AIMessageChunk") and not raw_type.endswith(
            "AIMessageChunk"
        ):
            return False
        if msg.get("tool_calls") or msg.get("tool_call_chunks"):
            return True
        for key in ("content", "content_blocks"):
            raw = msg.get(key)
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and _dict_block_is_tool_invocation(item):
                        return True
        return False
    return False


def _message_has_usage_metadata(msg: object) -> bool:
    """True when an AI message carries provider token usage (`usage_metadata`).

    Providers (Anthropic, OpenAI-compatible) may emit a final stream chunk that
    carries *only* `usage_metadata` — no text, no tool calls, no loop phase.
    Without this check, :func:`_ai_chunk_has_actionable_payload` drops such
    chunks at the runner, so token usage never reaches the TUI and step cards
    show `↑0 ↓0`. Mirrors the CLI-side filter in `chunk_filter.py`.
    """
    from langchain_core.messages import AIMessage, AIMessageChunk

    if isinstance(msg, (AIMessage, AIMessageChunk)):
        usage = getattr(msg, "usage_metadata", None)
        return isinstance(usage, dict) and bool(usage)
    if isinstance(msg, dict):
        raw_type = msg.get("type")
        if not isinstance(raw_type, str):
            return False
        if raw_type not in ("ai", "AIMessage", "AIMessageChunk") and not raw_type.endswith(
            "AIMessageChunk"
        ):
            return False
        body = msg.get("data") if isinstance(msg.get("data"), dict) else msg
        if not isinstance(body, dict):
            return False
        usage = body.get("usage_metadata")
        if isinstance(usage, dict) and usage:
            return True
        response = body.get("response_metadata")
        if isinstance(response, dict):
            for key in ("token_usage", "usage"):
                nested = response.get(key)
                if isinstance(nested, dict) and nested:
                    return True
    return False


def _ai_chunk_has_actionable_payload(msg: object) -> bool:
    """True when an AI message should be forwarded (text, tools, usage, or loop phase)."""
    from langchain_core.messages import AIMessage, AIMessageChunk

    if assistant_phase(msg) is not None:
        return True
    if _message_has_tool_invocation_metadata(msg):
        return True
    if _message_has_usage_metadata(msg):
        return True
    if isinstance(msg, (AIMessage, AIMessageChunk)):
        text = extract_text_from_message_content(msg.content)
        if bool(str(text or "").strip()):
            return True
        # Forward reasoning-only chunks (empty content but captured
        # thinking tokens in additional_kwargs["reasoning_content"]) so
        # the TUI step card Reasoning branch receives them.
        ak = getattr(msg, "additional_kwargs", None) or {}
        return bool(str(ak.get("reasoning_content") or "").strip())
    if isinstance(msg, dict):
        if assistant_phase(msg) is not None:
            return True
        if _message_has_tool_invocation_metadata(msg):
            return True
        if _message_has_usage_metadata(msg):
            return True
        from soothe.display.text_extract import extract_text_from_ai_message

        if bool("".join(extract_text_from_ai_message(msg)).strip()):
            return True
        # Forward reasoning-only wire dicts (empty content but
        # additional_kwargs["reasoning_content"] is present).
        ak = msg.get("additional_kwargs") if isinstance(msg.get("additional_kwargs"), dict) else {}
        return bool(str(ak.get("reasoning_content") or "").strip())
    return False


def _is_ai_messages_stream_chunk(chunk: object) -> bool:
    """True for `messages` chunks whose payload is assistant AI (not human/tool).

    Used so daemon clients receive full streamed assistant content from subgraphs
    and execute phases, not only tool rows. Empty AI chunks with no tool
    metadata are dropped to reduce stream volume.
    """
    if not isinstance(chunk, tuple) or len(chunk) != _STREAM_CHUNK_LEN:
        return False
    _namespace, mode, data = chunk
    if mode != "messages":
        return False
    if not isinstance(data, (list, tuple)) or len(data) < _MSG_PAIR_LEN:
        return False
    msg = data[0]
    from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

    if isinstance(msg, HumanMessage):
        return False
    if isinstance(msg, dict):
        raw_type = msg.get("type")
        if isinstance(raw_type, str):
            if raw_type in ("human", "HumanMessage", "HumanMessageChunk"):
                return False
            if raw_type in ("tool", "ToolMessage") or raw_type.endswith("ToolMessage"):
                return False
        elif not isinstance(raw_type, str):
            return False
    elif not isinstance(msg, (AIMessage, AIMessageChunk)):
        return False
    return _ai_chunk_has_actionable_payload(msg)


def _is_tool_call_update_chunk(chunk: object) -> bool:
    """Return True if chunk is a `custom` mode `soothe.stream.tool_call.update` event.

    Executor emits these for main-graph and subgraph tool invocations so the CLI
    can seed tool kwargs (step stats, file-change previews) before `ToolMessage`
    results arrive. Main-graph updates are not guaranteed on messages-mode AI
    chunks alone (parallel tool waves).

    Args:
        chunk: Deepagents stream chunk `(namespace, mode, data)`.

    Returns:
        True for custom tool_call_update events (any namespace, including root).
    """
    if not isinstance(chunk, tuple) or len(chunk) != _STREAM_CHUNK_LEN:
        return False
    _namespace, mode, data = chunk
    if mode != "custom":
        return False
    if not isinstance(data, dict):
        return False
    return str(data.get("type", "")) == STREAM_TOOL_CALL_UPDATE


def _is_subagent_wire_custom_chunk(chunk: object) -> bool:
    """Return True for namespaced `custom` curated `soothe.subagent.*` wire events."""
    if not isinstance(chunk, tuple) or len(chunk) != _STREAM_CHUNK_LEN:
        return False
    _namespace, mode, data = chunk
    if mode != "custom" or not isinstance(data, dict):
        return False
    event_type = data.get("type")
    if not isinstance(event_type, str):
        return False
    if not is_curated_subagent_wire_event_type(event_type):
        return False
    return is_custom_stream_payload_client_visible(data)


def _forward_messages_chunk(
    chunk: object,
) -> bool:
    """Whether to forward a `stream_event` chunk to WebSocket / TUI.

    Forwards:
    - `messages` mode: `ToolMessage` and `AIMessage` / `AIMessageChunk`
    - `custom` mode: `soothe.stream.tool_call.update` (main graph and subgraph)
    - `custom` mode: curated `soothe.subagent.*` progress (sparse metadata)
    - `custom` mode: `soothe.cognition.llm.call.boundary` (reasoning line break)
    - `custom` mode: stream heartbeat and dispatch-retry notices (spinner honesty)

    Args:
        chunk: Deepagents stream chunk `(namespace, mode, data)`.

    Returns:
        True if chunk should be forwarded.
    """
    if isinstance(chunk, tuple) and len(chunk) == _STREAM_CHUNK_LEN:
        _namespace, mode, data = chunk
        if mode == "custom" and isinstance(data, dict):
            if str(data.get("type", "")) in (STEP_HEARTBEAT_EVENT, STEP_DISPATCH_RETRY_EVENT):
                return True
            if _is_subagent_wire_custom_chunk(chunk):
                return True
            if _is_tool_call_update_chunk(chunk):
                return is_custom_stream_payload_client_visible(data)
            if str(data.get("type", "")) == LLM_CALL_BOUNDARY:
                return is_custom_stream_payload_client_visible(data)
            return False
    return _is_tool_stream_chunk(chunk) or _is_ai_messages_stream_chunk(chunk)


def _step_completed_ui_summary(event_data: dict[str, Any]) -> str:
    """Build the TUI step-card summary for a `step_completed` progress event.

    Successful steps keep `output_preview` (e.g. `Done [N tools]`) even when
    `error` carries a recoverable tool failure. Failed steps prefer the error
    text when present.
    """
    success = bool(event_data.get("success"))
    summary = str(event_data.get("output_preview") or ("Failed" if not success else "Done"))
    err = event_data.get("error")
    if not success and err:
        summary = f"Error: {str(err)[:50]}"
    return summary[:100]


def coerce_plan_phase_tokens(event_data: dict[str, Any]) -> int:
    """Coerce a plan-phase payload's `total_tokens_used` into a safe int.

    Accepts 0/absent (plan-mode label events carry totals only when the
    emitting station attached them).
    """
    from soothe.sloop.utils.token_usage import coerce_total_tokens_used

    return coerce_total_tokens_used(event_data.get("total_tokens_used"))


class StrangeLoopMixin:
    """StrangeLoop integration mixin.

    Mixed into SootheRunner -- all self.* attributes are defined
    on the concrete class.
    """

    async def _persisted_goal_interaction_mode(self, loop_id: str, core_agent: Any) -> Any:
        """Read the goal's persisted `interaction_mode` channel (RFC-LOOP-031 D1).

        Returns the channel value (`None` for an agent goal), or the
        ``_NO_PERSISTED_MODE`` sentinel when the checkpoint has no such channel
        or cannot be read — callers then keep the wire mode.
        """
        from soothe.sloop.orchestrator.checkpoint import strange_loop_configurable

        checkpointer = getattr(self, "_checkpointer", None)
        if checkpointer is None:
            graph = getattr(core_agent, "graph", None)
            checkpointer = getattr(graph, "checkpointer", None)
        if checkpointer is None:
            return _NO_PERSISTED_MODE
        try:
            snapshot = await checkpointer.aget_tuple(
                {"configurable": strange_loop_configurable(loop_id)}
            )
        except Exception:
            logger.warning(
                "[StrangeLoop] persisted interaction_mode read failed (loop=%s); "
                "keeping the wire mode",
                loop_id,
                exc_info=True,
            )
            return _NO_PERSISTED_MODE
        checkpoint = getattr(snapshot, "checkpoint", None) or {}
        values = checkpoint.get("channel_values") or {}
        if "interaction_mode" not in values:
            return _NO_PERSISTED_MODE
        mode = values.get("interaction_mode")
        return mode if mode in ("plan", "ask", "bypass") else None

    async def _run_strange_loop(
        self,
        user_input: str,
        *,
        thread_id: str | None = None,
        workspace: str | None = None,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        preferred_subagent: str | None = None,
        intake_scope: str | None = None,
        clarification_mode: str | None = None,
        interaction_mode: str | None = None,
        clarification_answer: bool = False,
        clarification_answers: list[str] | None = None,
        resume_interrupted: bool = False,
        approved_plan_path: str | None = None,
        autopilot_rail_id: str | None = None,
    ) -> AsyncGenerator[StreamChunk]:
        """Run StrangeLoop goal execution.

        Args:
            user_input: Goal description to execute.
            thread_id: Thread context for execution.
            workspace: Thread-specific workspace path.
            max_iterations: Maximum loop iterations.
            preferred_subagent: Optional subagent hint for routing.
            intake_scope: Optional client-forced task complexity
                (`minimal`|`simple`|`complex`).
            clarification_mode: Mode for this goal (`"auto"` / `"manual"`).
                Falls back to `config.agent.clarification.default_mode` when `None`.
            interaction_mode: Per-request CoreAgent interaction mode
                (`"agent"` / `"ask"` / `"plan"` / `"bypass"`).
            resume_interrupted: When True, recover an interrupted running goal.
            autopilot_rail_id: Optional builtin rail id; binds a
                `LoopRailInterpreter` to this goal before the graph runs.

        Yields:
            StreamChunk events during execution.
        """
        # Ensure thread_id is always a string (caller / daemon sets runner thread id; do not mutate here)
        tid = str(thread_id or self._current_thread_id or "")

        # RFC-214: Prior conversation is now in loop_messages ledger, not separate excerpts
        # One load for unified classification (tail) -,
        #
        # Materialize CoreAgent + durable LangGraph checkpointer before the
        # StrangeLoop graph compiles. `await_user` (planner-subagent review,
        # ask_user) uses `interrupt()`; without a checkpointer that pause is
        # not resumable and Approve / `Command(resume=...)` is a no-op.

        # When the caller flags this turn as a clarification answer (RFC-622),
        # the forced-scope hint is ignored so a bare word like "soothe" cannot
        # re-route the resumed goal.
        strange_loop_id = (self._client_loop_id_for_stream or tid).strip() or tid
        if resume_interrupted:
            logger.info("[StrangeLoop] resume_interrupted=True - recovering running checkpoint")

        # Emit loop started event
        display_goal = preview_step_title(user_input, max_len=100)
        yield custom_event(
            StrangeLoopStartedEvent(
                thread_id=tid,
                goal=display_goal,
                max_iterations=max_iterations,
            ).to_dict()
        )

        core_agent = await self._materialize_core_agent(interaction_mode)  # type: ignore[attr-defined]

        from soothe.sloop.strange_loop import StrangeLoop

        # RFC-LOOP-031 D1/D2: a turn that resumes an existing goal runs in the
        # mode that goal was started in, not the mode the client composer is
        # currently on. Read the persisted channel before selecting the graph
        # so graph selection, the per-step configurable and the guards agree.
        if clarification_answer or clarification_answers or resume_interrupted:
            persisted_mode = await self._persisted_goal_interaction_mode(
                strange_loop_id, core_agent
            )
            if persisted_mode is not _NO_PERSISTED_MODE and persisted_mode != interaction_mode:
                logger.info(
                    "[StrangeLoop] resume inherits goal interaction_mode=%s (wire=%s)",
                    persisted_mode,
                    interaction_mode,
                )
                interaction_mode = persisted_mode
                core_agent = await self._materialize_core_agent(interaction_mode)  # type: ignore[attr-defined]

        loop_agent = StrangeLoop(
            core_agent=core_agent,
            config=self._config,
        )
        self._live_loop_agent = loop_agent
        self._live_loop_interaction_mode = interaction_mode

        # Get shared PostgreSQL pool for high-concurrency support
        shared_pool = await self.get_sloop_shared_pool()

        # RFC-622: build the clarification policy from per-request mode + config defaults.
        # Constructed once per goal so the closed-over veritas chat model is reused
        # across all clarifications inside this run.
        from soothe.sloop.clarification.runtime_factory import (
            build_clarification_policy_for_runner,
        )

        try:
            clarification_policy = build_clarification_policy_for_runner(
                self._config,
                mode=clarification_mode,
                human_attached=True,
                thread_id=tid,
                loop_id=strange_loop_id,
            )
        except Exception:
            logger.exception(
                "[Clarification] failed to build policy; loop will defer all clarifications"
            )
            clarification_policy = None

        forced_complexity = None
        if intake_scope and not clarification_answer:
            try:
                forced_complexity = parse_intake_scope(intake_scope)
            except ValueError:
                logger.warning(
                    "[StrangeLoop] Ignoring invalid intake_scope=%r",
                    intake_scope,
                )
            if forced_complexity is not None:
                logger.info(
                    "[StrangeLoop] Client intake_scope=%s — forcing task complexity",
                    forced_complexity.value,
                )

        routing_classification = build_routing_classification(forced_complexity, preferred_subagent)

        # Loop status liveness heartbeat (follow-up):
        # While the loop runs, tick `updated_at` so periodic reconciliation can
        # trust the timestamp as a freshness signal and avoid demoting a live
        # `status="running"` row to `idle`.
        heartbeat_handle = _start_loop_heartbeat(self._config, strange_loop_id)
        increment_ai_message_count = False
        interrupted = False
        token_usage_accumulator = TokenUsageAccumulator()

        try:
            # Step-card titles compose from the goal text — on a
            # clarification-resume turn the input is the *answer*, so the
            # title goal switches to the restored original once the loop
            # re-emits it (`goal_restored` below).
            title_goal_text = user_input
            async for event_type, event_data in loop_agent.run_with_progress(
                goal=user_input,
                thread_id=tid,
                loop_id=strange_loop_id,
                workspace=workspace,
                max_iterations=max_iterations,
                routing_classification=routing_classification,
                preferred_subagent=preferred_subagent,
                shared_pool=shared_pool,  # Shared pool for high-concurrency
                clarification_policy=clarification_policy,
                clarification_answer=clarification_answer,
                clarification_answers=clarification_answers,
                resume_interrupted=resume_interrupted,
                interaction_mode=interaction_mode,
                approved_plan_path=approved_plan_path,
                autopilot_rail_id=autopilot_rail_id,
            ):
                if event_type == "iteration_started":
                    # Internal event - not shown to user
                    logger.info("[Loop] Iteration %d started", event_data["iteration"])

                elif event_type == "goal_restored":
                    # Clarification resume restored the original goal from CE —
                    # retitle subsequent step cards with it (the answer text is
                    # the turn input, not the goal). Consumed here; never
                    # forwarded to the wire.
                    restored = str(
                        (event_data or {}).get("goal", "") if isinstance(event_data, dict) else ""
                    ).strip()
                    if restored:
                        title_goal_text = restored

                elif event_type == "plan_decision":
                    logger.info(
                        "[Loop] Plan: %d steps (%s mode, cumulative: %d total, %d done)",
                        len(event_data.get("steps", [])),
                        event_data.get("execution_mode", ""),
                        event_data.get("total_steps", 0),
                        event_data.get("done_steps", 0),
                    )
                    yield custom_event(
                        StrangeLoopPlanDecisionEvent(
                            iteration=int(event_data.get("iteration", 0)),
                            steps=list(event_data.get("steps") or []),
                            execution_mode=str(event_data.get("execution_mode", "")),
                            task_complexity=str(event_data.get("task_complexity", "") or ""),
                            total_steps=int(event_data.get("total_steps", 0)),
                            done_steps=int(event_data.get("done_steps", 0)),
                        ).to_dict()
                    )

                elif event_type == "step_started":
                    # Step description: one-line preview (never echo a long brief).
                    # The generic root title carries the goal text so the card
                    # reads `Execute user goal: <goal>` in the TUI.
                    yield custom_event(
                        StrangeLoopStepStartedEvent(
                            step_id=str(event_data.get("step_id", "")),
                            description=step_title_with_goal(
                                event_data["description"], title_goal_text
                            ),
                        ).to_dict()
                    )

                elif event_type == "step_queued":
                    yield custom_event(
                        StrangeLoopStepQueuedEvent(
                            step_id=str(event_data.get("step_id", "")),
                            description=step_title_with_goal(
                                event_data["description"], title_goal_text
                            ),
                        ).to_dict()
                    )

                elif event_type == "step_completion_report":
                    summary = str(event_data.get("summary", "")).strip()
                    if summary:
                        yield custom_event(
                            LoopAgentReasonEvent(
                                status="",
                                progress="",
                                plan_reasoning=summary,
                                iteration=int(event_data.get("iteration", 0)),
                                plan_action="",
                                last_agent_message=str(
                                    event_data.get("last_agent_message", "") or ""
                                ).strip(),
                            ).to_dict()
                        )

                elif event_type == "step_retry":
                    # Live in-execution retry (same-thread recovery): the
                    # step card stays `running` while the executor backs off.
                    yield custom_event(
                        StrangeLoopStepRetryEvent(
                            step_id=str(event_data.get("step_id", "")),
                            attempt=int(event_data.get("attempt", 1)),
                            max_attempts=int(event_data.get("max_attempts", 1)),
                            error_preview=str(event_data.get("error_preview", "")),
                            prior_tool_calls=int(event_data.get("prior_tool_calls", 0)),
                            prior_duration_ms=int(event_data.get("prior_duration_ms", 0)),
                            next_backoff_ms=int(event_data.get("next_backoff_ms", 0)),
                            context_percentage_consumed=float(
                                event_data.get("context_percentage_consumed") or 0.0
                            ),
                        ).to_dict()
                    )

                elif event_type == "step_completed":
                    # Step result
                    success = bool(event_data["success"])
                    summary = _step_completed_ui_summary(event_data)

                    clarification = event_data.get("clarification")
                    from soothe.sloop.utils.token_usage import coerce_total_tokens_used

                    total_tokens_used = coerce_total_tokens_used(
                        event_data.get("total_tokens_used")
                    )
                    yield custom_event(
                        StrangeLoopStepCompletedEvent(
                            step_id=str(event_data.get("step_id", "")),
                            success=success,
                            summary=summary,
                            duration_ms=event_data["duration_ms"],
                            tool_call_count=event_data.get("tool_call_count", 0),
                            clarification=clarification
                            if isinstance(clarification, dict)
                            else None,
                            total_tokens_used=total_tokens_used,
                            token_usage_source=str(event_data.get("token_usage_source") or ""),
                            token_usage=token_usage_accumulator.snapshot(),
                            retry_attempt=int(event_data.get("retry_attempt", 1)),
                            recovered_by_retry=bool(event_data.get("recovered_by_retry", False)),
                            prior_attempts_tool_calls=int(
                                event_data.get("prior_attempts_tool_calls", 0)
                            ),
                            prior_attempts_duration_ms=int(
                                event_data.get("prior_attempts_duration_ms", 0)
                            ),
                            context_percentage_consumed=float(
                                event_data.get("context_percentage_consumed") or 0.0
                            ),
                            reason=str(event_data.get("reason") or "").strip() or None,
                        ).to_dict()
                    )

                elif event_type == CLARIFICATION_REQUESTED:
                    # RFC-622 / RFC-623: surface the pending question to the TUI so it
                    # can suppress the stream-end "Stream ended unexpectedly" safety net.
                    # RFC-633: forward plan_path / plan_markdown for the planner review card.
                    payload = event_data if isinstance(event_data, dict) else {}
                    requested = ClarificationRequestedEvent(
                        questions=list(payload.get("questions") or []),
                        origin_node=str(payload.get("origin_node") or ""),
                        mode=payload.get("mode")
                        if payload.get("mode") in ("manual", "auto", "auto_confirm")
                        else "manual",
                        plan_path=str(payload.get("plan_path") or ""),
                        plan_markdown=str(payload.get("plan_markdown") or ""),
                        step_id=str(payload.get("step_id") or ""),
                    )
                    # Pass the auto_confirm proposal through: a surface starts
                    # its confirm window from these keys, so dropping them (as
                    # the previous re-projection did) hid the confirm semantics.
                    for key in ("auto_answer", "confidence", "confirm_timeout_s"):
                        if key in payload:
                            setattr(requested, key, payload[key])
                    yield custom_event(requested.to_dict())

                elif event_type == CLARIFICATION_ANSWERED:
                    payload = event_data if isinstance(event_data, dict) else {}
                    source = payload.get("source")
                    if source not in ("human", "veritas", "fallback", "retry"):
                        source = "human"
                    confidence = payload.get("confidence")
                    yield custom_event(
                        ClarificationAnsweredEvent(
                            source=source,
                            confidence=float(confidence)
                            if isinstance(confidence, (int, float))
                            else None,
                            defer=bool(payload.get("defer", False)),
                        ).to_dict()
                    )

                elif event_type == CLARIFICATION_DEFERRED:
                    payload = event_data if isinstance(event_data, dict) else {}
                    questions_raw = payload.get("questions") or []
                    questions = (
                        [str(q) for q in questions_raw] if isinstance(questions_raw, list) else []
                    )
                    yield custom_event(
                        ClarificationDeferredEvent(
                            reason=str(payload.get("reason") or ""),
                            question_summary=str(payload.get("question_summary") or ""),
                            questions=questions,
                            defer_kind=str(payload.get("defer_kind") or ""),
                        ).to_dict()
                    )

                elif event_type == "stream_event":
                    # Forward full `messages` stream for AI + tool payloads (no strip).
                    # Forward custom tool_call_update (main + subgraph).
                    if _forward_messages_chunk(event_data):
                        token_usage_accumulator.observe(event_data)
                        yield event_data

                elif event_type == "plan_phase_status":
                    label = str(event_data.get("label", "")).strip()
                    if label:
                        from soothe.sloop.utils.token_usage import (
                            coerce_total_tokens_used,
                        )

                        total_tokens_used = coerce_total_tokens_used(
                            event_data.get("total_tokens_used")
                        )
                        yield custom_event(
                            StrangeLoopPlanPhaseStatusEvent(
                                label=label,
                                total_tokens_used=total_tokens_used,
                                token_usage_source=str(event_data.get("token_usage_source") or ""),
                                token_usage=token_usage_accumulator.snapshot(),
                            ).to_dict()
                        )

                elif event_type == "wired_subagent_started":
                    payload = event_data if isinstance(event_data, dict) else {}
                    yield custom_event(
                        WiredSubagentStartedEvent(
                            subagent=str(payload.get("subagent") or ""),
                            invocation_id=str(payload.get("invocation_id") or ""),
                            step_id=str(payload.get("step_id") or ""),
                            description=str(payload.get("description") or ""),
                        ).to_dict()
                    )

                elif event_type == "wired_subagent_completed":
                    payload = event_data if isinstance(event_data, dict) else {}
                    yield custom_event(
                        WiredSubagentCompletedEvent(
                            subagent=str(payload.get("subagent") or ""),
                            invocation_id=str(payload.get("invocation_id") or ""),
                            step_id=str(payload.get("step_id") or ""),
                            duration_ms=int(payload.get("duration_ms") or 0),
                            summary=str(payload.get("summary") or "Done"),
                        ).to_dict()
                    )

                elif event_type == "wired_subagent_failed":
                    payload = event_data if isinstance(event_data, dict) else {}
                    yield custom_event(
                        WiredSubagentFailedEvent(
                            subagent=str(payload.get("subagent") or ""),
                            invocation_id=str(payload.get("invocation_id") or ""),
                            step_id=str(payload.get("step_id") or ""),
                            duration_ms=int(payload.get("duration_ms") or 0),
                            summary=str(payload.get("summary") or "Failed"),
                            error=str(payload.get("error") or ""),
                        ).to_dict()
                    )

                elif event_type == "wired_subagent_cancelled":
                    payload = event_data if isinstance(event_data, dict) else {}
                    yield custom_event(
                        WiredSubagentCancelledEvent(
                            subagent=str(payload.get("subagent") or ""),
                            invocation_id=str(payload.get("invocation_id") or ""),
                            step_id=str(payload.get("step_id") or ""),
                            duration_ms=int(payload.get("duration_ms") or 0),
                            summary=str(payload.get("summary") or "Cancelled"),
                        ).to_dict()
                    )

                elif event_type == "plan_synthesis_started":
                    yield custom_event(
                        StrangeLoopPlanPhaseStatusEvent(
                            label="Synthesizing plan",
                            total_tokens_used=coerce_plan_phase_tokens(event_data),
                            token_usage_source=str(event_data.get("token_usage_source") or ""),
                            token_usage=token_usage_accumulator.snapshot(),
                        ).to_dict()
                    )

                elif event_type == "plan_synthesis_completed":
                    yield custom_event(
                        StrangeLoopPlanPhaseStatusEvent(
                            label="Plan ready",
                            total_tokens_used=coerce_plan_phase_tokens(event_data),
                            token_usage_source=str(event_data.get("token_usage_source") or ""),
                            token_usage=token_usage_accumulator.snapshot(),
                        ).to_dict()
                    )

                elif event_type == "plan_refinement_started":
                    yield custom_event(
                        StrangeLoopPlanPhaseStatusEvent(
                            label="Refining plan",
                            total_tokens_used=coerce_plan_phase_tokens(event_data),
                            token_usage_source=str(event_data.get("token_usage_source") or ""),
                            token_usage=token_usage_accumulator.snapshot(),
                        ).to_dict()
                    )

                elif event_type == "plan_refinement_completed":
                    yield custom_event(
                        StrangeLoopPlanPhaseStatusEvent(
                            label="Refined plan ready",
                            total_tokens_used=coerce_plan_phase_tokens(event_data),
                            token_usage_source=str(event_data.get("token_usage_source") or ""),
                            token_usage=token_usage_accumulator.snapshot(),
                        ).to_dict()
                    )

                elif event_type == "plan_refinement_failed":
                    yield custom_event(
                        StrangeLoopPlanPhaseStatusEvent(label="Refinement failed").to_dict()
                    )

                elif event_type == "iteration_completed":
                    # Internal - used for debugging only
                    # progress is a descriptive string (none/low/medium/high/complete), not numeric
                    logger.info(
                        "[Loop] Iteration %d completed (status=%s, progress=%s)",
                        event_data["iteration"],
                        event_data["status"],
                        event_data["progress"],
                    )

                elif event_type == "completed":
                    if isinstance(event_data, dict):
                        final_result = event_data["result"]
                        n_act_steps = int(event_data.get("step_results_count", 0))
                        skip_goal_completion_wire_duplicate = bool(
                            event_data.get("skip_goal_completion_wire_duplicate")
                        )
                    else:
                        final_result = event_data
                        n_act_steps = 0
                        skip_goal_completion_wire_duplicate = False

                    evidence = (final_result.evidence_summary or "")[:500]
                    completion_summary = resolve_plan_action_text(final_result).strip()
                    if not completion_summary:
                        completion_summary = (
                            f"{n_act_steps} step(s) complete"
                            if n_act_steps
                            else (final_result.status or "complete")
                        )
                    completion_summary = completion_summary[:240]
                    final_stdout: str | None = None
                    if final_result.status == "done" and not skip_goal_completion_wire_duplicate:
                        raw = (final_result.full_output or "").strip()
                        if raw:
                            cap = _AGENTIC_FINAL_STDOUT_CAP
                            final_stdout = raw[:cap] if len(raw) > cap else raw

                    if final_stdout:
                        yield loop_assistant_messages_chunk(
                            content=final_stdout,
                            phase="goal_completion",
                            thread_id=tid,
                            iteration=None,
                        )

                    completed_total = (
                        int(event_data.get("total_tokens_used") or 0)
                        if isinstance(event_data, dict)
                        else 0
                    )
                    yield custom_event(
                        StrangeLoopCompletedEvent(
                            thread_id=tid,
                            status=final_result.status,
                            goal_progress=final_result.goal_progress,
                            evidence_summary=evidence,
                            goal=display_goal,  # Pass goal for CLI trophy display
                            completion_summary=completion_summary,
                            total_steps=n_act_steps,
                            # Bug #3: forward the plan-mode approve follow-on
                            # handoff so the daemon enqueues the exec goal.
                            follow_on=_follow_on_wire(getattr(final_result, "follow_on", None)),
                            total_tokens_used=completed_total,
                            token_usage_source=(
                                str(event_data.get("token_usage_source") or "")
                                if isinstance(event_data, dict)
                                else ""
                            ),
                            token_usage=token_usage_accumulator.snapshot(),
                        ).to_dict()
                    )

                    logger.info(
                        "[Runner] StrangeLoop completed (status=%s, progress=%s)",
                        final_result.status,
                        final_result.goal_progress,
                    )

                    increment_ai_message_count = True

                elif event_type == "fatal_error":
                    # Surface fatal loop errors (e.g. LLM auth failures) to the
                    # TUI immediately. Don't emit StrangeLoopCompleted here —
                    # the graph continues to ROOT_EVAL → FINALIZE, which emits
                    # `completed` with a proper completion report. If the
                    # graph never reaches FINALIZE (e.g. crash), the TUI's
                    # stream-end safety net surfaces the error instead.
                    error_msg = str(event_data.get("error") or "Fatal error")
                    yield custom_event({"type": ERROR, "error": error_msg})
                    logger.error(
                        "[Runner] Fatal error surfaced to TUI: %s (loop=%s)",
                        error_msg,
                        strange_loop_id,
                    )

        except asyncio.CancelledError:
            # Only cooperative Task.cancel() (daemon cancel_event / disconnect) should
            # mark the goal interrupted. Libraries may raise CancelledError without
            # cancelling this task — leave interrupted=False and re-raise so the
            # worker can retry without treating it as a user cancel.
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                interrupted = True
                raise
            logger.error(
                "[Runner] Unexpected CancelledError without task cancellation "
                "(loop=%s); not marking goal interrupted (worker may retry)",
                strange_loop_id,
                exc_info=True,
            )
            raise
        finally:
            if interrupted:
                await _touch_loop_after_interrupt(self._config, strange_loop_id)
                # RFC-214: best-effort `goal_interrupted` ledger marker for the
                # cancelled goal's partial work. The daemon cancel path
                # (`_suspend_active_context_goals_for_interrupt`) normally writes
                # this, but a hard client disconnect lands here too. Swallowed on
                # failure.
                await _mark_interrupted_goal_ledger(self._config, strange_loop_id)
                # Clear the relay_state graph channel so stale clarification
                # interrupts from the cancelled goal do not leak into the next
                # goal submitted in this loop. Without this, the new goal
                # hydrates the stale inbox, rapidly re-dispatches empty steps,
                # and trips the circuit breaker (cancel → resubmit bug).
                if self._live_loop_agent is not None:
                    await _clear_relay_state_on_cancel(
                        self._live_loop_agent, self._config, strange_loop_id
                    )
                # Kill in-flight run_command / run_background children for this
                # workspace so cancel does not leave orphaned shells.
                await _drain_workspace_shells_on_cancel(workspace)
            else:
                await _gc_workspace_shell_markers(workspace)
            if increment_ai_message_count:
                await _increment_loop_ai_message_count(self._config, strange_loop_id)
            await heartbeat_handle.stop()
            self._live_loop_agent = None
            self._live_loop_interaction_mode = None


async def _increment_loop_ai_message_count(config: Any, loop_id: str) -> None:
    """Bump loop AI message counter before the worker request finishes."""
    try:
        from soothe.sloop.checkpoints.manager import (
            StrangeLoopCheckpointPersistenceManager,
        )

        pm = await StrangeLoopCheckpointPersistenceManager.for_shared_checkpoint_pool(config)
        try:
            await pm.increment_loop_message_count(loop_id, ai=1)
        finally:
            await pm.close()
    except Exception:
        logger.warning(
            "Failed to increment ai_message_count for loop %s",
            loop_id,
            exc_info=True,
        )
