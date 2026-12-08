"""StrangeLoop-specific message types with thread/iteration context."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from pydantic import Field

from soothe.sloop.orchestrator.stations import PLANNING_LEDGER_PHASES
from soothe.ux.loop_stream import LOOP_ASSISTANT_OUTPUT_PHASES as ASSISTANT_OUTPUT_PHASES

if TYPE_CHECKING:
    from soothe.sloop.state.schemas import LoopState


def _char_split_for_trim(text: str, chunk_size: int = 400) -> list[str]:
    """Split long single-line execute output for `trim_messages` partial strategy."""
    if not text:
        return [""]
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


def compact_execute_ai_message(msg: Any, max_tokens: int) -> Any:
    """Bound execute-step AI ledger text using langchain `trim_messages`."""
    if max_tokens <= 0:
        return msg
    from langchain_core.messages import BaseMessage, trim_messages

    if not isinstance(msg, BaseMessage):
        return msg
    if not type(msg).__name__.endswith("AIMessage"):
        return msg

    trimmed = trim_messages(
        [msg],
        max_tokens=max_tokens,
        token_counter="approximate",
        strategy="last",
        allow_partial=True,
        text_splitter=_char_split_for_trim,
    )
    if not trimmed:
        return msg
    compact = trimmed[0]
    if compact is msg:
        return msg
    copier = getattr(msg, "model_copy", None)
    if callable(copier):
        return copier(update={"content": compact.content})
    return compact


def _record_ledger_message(
    context_engine: Any | None,
    msg: Any,
    phase: str,
) -> None:
    """Record a message to the CE LedgerManager.

    When `context_engine` is provided, writes to the CE ledger.
    The `loop_messages` property on LoopState automatically reflects CE
    state when bound — no explicit sync call is needed.

    Args:
        context_engine: ContextEngine instance for LedgerManager writes.
            Must be provided in production code. Tests without CE must
            use a sqlite :memory: ContextEngine instance.
        msg: Message to record (should be a BaseMessage subclass).
        phase: Phase tag (e.g., `execute_step`, `goal_completion`).

    Raises:
        ValueError: If context_engine is None (production code must provide CE).
    """
    if context_engine is None:
        raise ValueError("_record_ledger_message requires a ContextEngine instance")
    from langchain_core.messages import BaseMessage

    if isinstance(msg, BaseMessage):
        if phase == "execute_step" and type(msg).__name__.endswith("AIMessage"):
            max_tokens = int(getattr(context_engine, "execute_ai_ledger_max_tokens", 0) or 0)
            msg = compact_execute_ai_message(msg, max_tokens)
        context_engine.ledger.record_message(msg, phase)
    else:
        import logging

        logging.getLogger(__name__).warning(
            "_record_ledger_message: non-BaseMessage dropped: %s", type(msg)
        )


def message_step_kind(msg: Any) -> str | None:
    """Return the executing step's kind tagged on a ledger message, if any.

    Mirrors the `step_id` tagging convention: the attribute is read directly
    first, then from `additional_kwargs` (the serialized round-trip form).

    Args:
        msg: Ledger message (`BaseMessage` or dict-backed equivalent).

    Returns:
        The tagged step kind (e.g. ``"eval"`` for coverage-audit steps) or None.
    """
    kind = getattr(msg, "step_kind", None)
    if isinstance(kind, str) and kind.strip():
        return kind.strip()
    add = getattr(msg, "additional_kwargs", None) or {}
    if isinstance(add, dict):
        v = add.get("step_kind")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def last_ledger_ai_content(state: LoopState) -> str:
    """Return content of the last non-planning `LoopAIMessage` in ledger.

    Used by goal completion when `require_goal_completion=False` to provide
    the user with the most recent non-planning assistant response from the
    ledger. Historical plan-spine ledger turns (and intake/preamble) must not
    be surfaced as final user output in `ledger_direct` completion mode.
    Coverage-audit step outputs (`step_kind="eval"`) are skipped too: they
    carry a verdict narration, not the user-facing deliverable.

    Args:
        state: LoopState with populated `loop_messages`.

    Returns:
        Content of the last non-planning AI message, or empty string if none found.
    """
    # Dual-read: planning ledger phases + preamble (ancestor context, not output).
    planning_phases = PLANNING_LEDGER_PHASES | {"preamble"}
    for msg in reversed(state.loop_messages):
        if (
            isinstance(msg, LoopAIMessage)
            and msg.content
            and (getattr(msg, "phase", None) not in planning_phases)
            and message_step_kind(msg) != "eval"
        ):
            text = msg.content.strip()
            if text:
                return text
    return ""


def last_step_output_content(
    state: LoopState,
    goal_steps: dict[str, Any] | Any | None = None,
) -> str:
    """Return AI text from the latest completed deliverable step.

    Used by goal completion `LEDGER_DIRECT` passthrough to surface the
    actual step deliverable (e.g. a design draft) rather than just the last
    ledger message. Coverage-audit steps (`kind="eval"`) are skipped: they
    carry a verdict, not the deliverable. When no non-eval step exists, the
    latest eval step is used. Falls back to `last_ledger_ai_content` when the
    selected step has no AI output.

    Args:
        state: LoopState with populated `loop_messages` (for fallback).
        goal_steps: `StepDAG.nodes` dict (or a `StepDAG` with a `nodes`
            attribute). When None, returns the ledger fallback.

    Returns:
        Concatenated AI message text from the selected step's
        `execution.output_messages`, or `last_ledger_ai_content` if empty.
    """
    if goal_steps is not None and hasattr(goal_steps, "nodes"):
        goal_steps = goal_steps.nodes
    if not goal_steps:
        return last_ledger_ai_content(state)

    completed = [
        n
        for n in goal_steps.values()
        if getattr(n, "status", None) == "completed" and getattr(n, "execution", None) is not None
    ]
    if not completed:
        return last_ledger_ai_content(state)

    completed.sort(
        key=lambda n: (getattr(n, "plan_iteration", 0), getattr(n, "id", "")),
        reverse=True,
    )
    # Prefer the latest non-eval completed step: eval steps carry a coverage
    # verdict, not the user-facing deliverable.
    last = next(
        (n for n in completed if getattr(n, "kind", "") != "eval"),
        completed[0],
    )

    output_msgs = getattr(last.execution, "output_messages", None) or []
    parts: list[str] = []
    for msg in output_msgs:
        if not isinstance(msg, dict):
            msg_str = str(msg)
            if msg_str.strip():
                parts.append(msg_str)
            continue
        role = msg.get("role") or msg.get("type", "")
        if role in ("assistant", "ai"):
            content = msg.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    str(block.get("text", "")) if isinstance(block, dict) else str(block)
                    for block in content
                )
            if content and str(content).strip():
                parts.append(str(content))

    text = "\n".join(parts).strip()
    if text:
        return text
    return last_ledger_ai_content(state)


def loop_message_assistant_output_phase(msg: Any) -> str | None:
    """Return `phase` when `msg` is a loop-tagged assistant-output message."""
    if msg is None:
        return None
    phase = getattr(msg, "phase", None)
    if isinstance(phase, str) and phase in ASSISTANT_OUTPUT_PHASES:
        return phase
    if isinstance(msg, dict):
        p = msg.get("phase")
        if isinstance(p, str) and p in ASSISTANT_OUTPUT_PHASES:
            return p
    return None


class LoopHumanMessage(HumanMessage):
    """StrangeLoop HumanMessage with thread/iteration context.

    Extends HumanMessage to capture thread id, iteration, goal summary,
    execution phase, wave id, and CoreAgent dedup id. All fields are optional
    to support all message creation points uniformly.
    """

    # StrangeLoop context fields (all optional)
    thread_id: str | None = None
    iteration: int | None = None
    goal_summary: str | None = Field(default=None, max_length=200)
    workspace: str | None = None
    phase: (
        Literal[
            "intake",
            "intent_classify",  # persisted intake alias
            "evaluate",  # persisted plan-spine phase
            "assess",  # persisted plan-spine phase
            "plan_assess",  # persisted plan-spine phase
            "generate_plan",  # persisted plan-spine phase
            "plan_generate",  # persisted plan-spine phase
            "analyze_gaps",  # persisted plan-spine phase
            "plan_gap_analysis",  # persisted plan-spine phase
            "execute_wave",
            "execute_step",
            "goal_completion",  # wire-stable
            "goal_interrupted",
            "chitchat",
            "finalize",  # station id (prefer goal_completion for wire)
            "preamble",  # ancestor (user,ai) pairs
        ]
        | None
    ) = None
    wave_id: str | None = None  # UUID[:8] for wave tracking
    # RFC-214: Reference to original CoreAgent message for dedup during ledger projection
    core_agent_message_id: str | None = None

    # Preserve langchain type discrimination
    type: Literal["human"] = "human"


class LoopAIMessage(AIMessage):
    """StrangeLoop AIMessage with iteration metadata.

    Extends AIMessage to preserve response_metadata for token extraction,
    usage_metadata for standardized counts, tool_calls, and StrangeLoop
    context (iteration, phase, CoreAgent dedup id) and an optional detailed
    step completion report. Rarely directly instantiated — CoreAgent returns
    AIMessage/AIMessageChunk from `.astream()`.
    """

    # StrangeLoop context fields (optional)
    thread_id: str | None = None
    iteration: int | None = None
    phase: str | None = None
    wave_id: str | None = None
    step_report: str | None = None
    # RFC-214: Reference to original CoreAgent message for dedup during ledger projection
    core_agent_message_id: str | None = None

    # Inherited: response_metadata, usage_metadata, tool_calls, content
    type: Literal["ai"] = "ai"


class LoopAIMessageChunk(AIMessageChunk):
    """Streaming AI chunk with StrangeLoop `phase` metadata."""

    thread_id: str | None = None
    iteration: int | None = None
    phase: str | None = None
    wave_id: str | None = None

    type: Literal["AIMessageChunk"] = "AIMessageChunk"


def loop_assistant_messages_chunk(
    *,
    content: str,
    phase: str,
    thread_id: str,
    iteration: int | None = None,
) -> tuple[tuple[str, ...], str, tuple[LoopAIMessage, dict[str, Any]]]:
    """Build a root `messages`-mode stream chunk for piggybacked assistant text."""
    if phase not in ASSISTANT_OUTPUT_PHASES:
        raise ValueError(f"Invalid assistant output phase: {phase}")
    msg = LoopAIMessage(content=content, thread_id=thread_id, iteration=iteration, phase=phase)
    return ((), "messages", (msg, {}))


def tag_messages_stream_chunk_for_assistant_phase(
    chunk: Any,
    *,
    phase: str,
    thread_id: str,
    iteration: int | None = None,
) -> Any:
    """Tag AI payloads in a LangGraph `messages` chunk with a loop assistant `phase`."""
    if phase not in ASSISTANT_OUTPUT_PHASES:
        raise ValueError(f"Invalid assistant output phase: {phase}")
    from langchain_core.messages import AIMessage as LCAIMessage
    from langchain_core.messages import AIMessageChunk as LCAIMessageChunk
    from langchain_core.messages import ToolMessage

    from soothe.sloop.utils.stream_normalize import parse_tuple_stream_chunk

    parsed = parse_tuple_stream_chunk(chunk)
    if parsed is None:
        return chunk
    namespace, mode, data = parsed
    if mode != "messages" or not isinstance(data, (tuple, list)) or len(data) < 2:
        return chunk
    msg, meta = data[0], data[1]
    if isinstance(msg, ToolMessage):
        return chunk
    if loop_message_assistant_output_phase(msg) == phase:
        return chunk
    if isinstance(msg, LCAIMessageChunk):
        tagged = LoopAIMessageChunk.model_validate(
            {
                **msg.model_dump(),
                "thread_id": thread_id,
                "iteration": iteration,
                "phase": phase,
            }
        )
        return (namespace, mode, (tagged, meta))
    if isinstance(msg, LCAIMessage):
        tagged = LoopAIMessage.model_validate(
            {
                **msg.model_dump(),
                "thread_id": thread_id,
                "iteration": iteration,
                "phase": phase,
            }
        )
        return (namespace, mode, (tagged, meta))
    return chunk


def tag_messages_stream_chunk_for_goal_completion(
    chunk: Any,
    *,
    thread_id: str,
    iteration: int,
) -> Any:
    """Tag AI payloads in a LangGraph `messages` chunk with `phase=goal_completion`."""
    return tag_messages_stream_chunk_for_assistant_phase(
        chunk,
        phase="goal_completion",
        thread_id=thread_id,
        iteration=iteration,
    )
