"""Dataclasses and types for execute wave management."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import BaseMessage

from soothe.sloop.state.schemas import StepAction, StepExecutionRecord

# `task` tool return text cap per invocation before joining (delegate finals).
_DELEGATE_FINAL_PER_TASK_CAP = 80_000

# Hard content cap applied at `StepCompletionReport` construction: every text
# field is clipped up front so the TUI, events, and summary consumers all
# receive consistently bounded inputs.
_CONTENT_CAP = 8000

# Display cap for `StepCompletionReport.last_agent_message`: the field rides
# a display-only event into the TUI cognition card, so an oversized final
# assistant message is clipped to a sane preview length.
_LAST_AGENT_MESSAGE_DISPLAY_CAP = 4000

_TUPLE_LEN = 3

# Type for stream events yielded during execution
StreamEvent = tuple[tuple[str, ...], str, Any]  # (namespace, mode, data)


@dataclass(frozen=True, slots=True)
class StepResumeRouting:
    """Clarification-resume routing for one execute wave (station → executor).

    The consumed answer belongs to exactly one step — the ticket's owner —
    and every step with a still-unanswered ticket stays out of the wave so a
    re-dispatch cannot park on its own stale entry. Carrying the trio as one
    object keeps the contract explicit (loop 7e4b: the shared payload was
    consumed by whichever step streamed first, and siblings inherited another
    step's resume ticket duration).

    Attributes:
        owner_step_id: Consumed ticket's owning step; the only step that
            receives `Command(resume=payload)`, the ask_user marker, and the
            interrupted-thread reuse.
        payload: Merged id-keyed resume payload built from the consumed batch
            (only meaningful together with a non-None `owner_step_id`).
        blocked_step_ids: Steps with an unanswered ticket (owner excluded) —
            excluded from dispatch in both execution modes.
    """

    owner_step_id: str | None = None
    payload: dict[str, Any] | None = None
    blocked_step_ids: frozenset[str] = frozenset()


@dataclass
class _ExecuteStepResult:
    """Collected result from execute-step stream.

    Used instead of raw tuple for clarity and extensibility.
    """

    events: list[Any] = field(default_factory=list)
    step_result: StepExecutionRecord | None = None
    messages: list[BaseMessage] = field(default_factory=list)
    delegate_final: str = ""
    output: str = ""  # Accumulated text chunks for ledger fallback
    human_core_agent_message_id: str | None = None
    ai_core_agent_message_id: str | None = None
    # True when a clarification (tool_approval / ask_user) interrupt paused the
    # step mid-stream. Step-completion LLM calls (deliverable assess, close
    # report, cognition summary) are skipped because the step resumes after the
    # user answers — any summary now is stale and wasted cost.
    paused_by_clarification: bool = False
    # Canonical final assistant text, decided once per step after the
    # continuation/retry merges (last-hop text, budget-pre-hop text, or
    # payload-stripped buffer). Ledger pair construction and report pairs
    # read this field instead of re-deriving content from `messages`.
    final_assistant_text: str = ""
    # Dispatch-time step envelope (the exact human input the CoreAgent saw).
    # Ledger pair construction and report pairs read this field instead of
    # recomposing; empty on failure paths that never composed one, where
    # consumers fall back to recomposition.
    envelope: str = ""

    def __post_init__(self) -> None:
        if self.events is None:
            self.events = []
        if self.messages is None:
            self.messages = []


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    """Per-tool outcome metadata collected from one Act stream.

    `metadata` holds the open-ended payload produced by
    `generate_outcome_metadata`; typed properties expose the keys the executor
    and its deliverable gate read. `to_dict()` projects the bundle back to the
    payload shape at the ledger/wire boundary.
    """

    metadata: dict[str, Any]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolOutcome:
        """Wrap one generated outcome metadata dict."""
        return cls(metadata=data)

    def to_dict(self) -> dict[str, Any]:
        """Return the ledger/wire projection of this outcome."""
        return dict(self.metadata)

    @property
    def has_error(self) -> bool:
        """Whether the tool result was flagged as an error."""
        return bool(self.metadata.get("has_error"))

    @property
    def error_preview(self) -> str | None:
        """First 100 chars of the tool error, when present."""
        preview = self.metadata.get("error_preview")
        return str(preview) if preview is not None else None

    @property
    def tool_name(self) -> str | None:
        """Name of the tool that produced this outcome."""
        name = self.metadata.get("tool_name")
        return str(name) if name is not None else None


@dataclass(frozen=True, slots=True)
class _StreamCollectChunk:
    """One yield from `Executor._collect_stream` (extension).

    Two modes:
    - Wire event: `event` set, other summary fields at defaults.
    - Final summary: `output` set with accumulated act-stream results.
    """

    output: str | None = None
    event: StreamEvent | None = None
    main_tool_count: int = 0
    messages: tuple[BaseMessage, ...] = ()
    delegate_final: str = ""
    outcomes: tuple[ToolOutcome, ...] = ()
    has_error: bool = False
    subgraph_tool_count: int = 0
    execution_metrics: dict[str, int] = field(default_factory=dict)
    latest_todos: list[dict[str, Any]] | None = None
    # Non-empty stripped lines the collector appended to the output buffer
    # from tool results (post-truncation). The fallback-output stripper
    # matches exactly these lines, so truncated tool payloads cannot leak
    # into ledger AI content.
    tool_payload_lines: frozenset[str] = frozenset()

    @classmethod
    def wire_event(cls, event: StreamEvent) -> _StreamCollectChunk:
        """Immediate display chunk for TUI / parallel live-event fan-out."""
        return cls(event=event)

    @classmethod
    def finalized(
        cls,
        *,
        output: str,
        main_tool_count: int,
        messages: list[BaseMessage],
        delegate_final: str,
        outcomes: list[ToolOutcome],
        has_error: bool,
        subgraph_tool_count: int,
        execution_metrics: dict[str, int] | None = None,
        latest_todos: list[dict[str, Any]] | None = None,
        tool_payload_lines: frozenset[str] | None = None,
    ) -> _StreamCollectChunk:
        """Terminal aggregate after the act stream completes."""
        return cls(
            output=output,
            main_tool_count=main_tool_count,
            messages=tuple(messages),
            delegate_final=delegate_final,
            outcomes=tuple(outcomes),
            has_error=has_error,
            subgraph_tool_count=subgraph_tool_count,
            execution_metrics=dict(execution_metrics or {}),
            latest_todos=latest_todos,
            tool_payload_lines=tool_payload_lines or frozenset(),
        )


@dataclass(frozen=True, slots=True)
class _PendingInterruptFetch:
    """Result of reading LangGraph interrupts after an execute stream ends."""

    pending_interrupts: dict[str, Any] = field(default_factory=dict)
    interrupt_occurred: bool = False
    captured_clarification: bool = False
    # Structured ask_user present but detector rejected it (empty questions, etc.).
    uncapturable_ask_user: bool = False
    # IG-843: resume payload for an execute-origin ask whose questions were
    # already answered — the prior answer is replayed instead of re-asking.
    already_answered_resume: dict[str, Any] | None = None


@dataclass(slots=True)
class _StepCaptureState:
    """Per-step clarification capture flags for one `_run_step`.

    ``captured_for_step`` is set only when *this* step's stream captured a
    clarification interrupt for its own `step_id` — never merely because a
    sibling parked a ticket at the shared wave inbox head. All four shared-head
    gates (deliverable break, `GraphInterrupt` early return, post-stream
    classification, pause-result emission) read this flag instead of
    `RelayInbox.head`, so a sibling's pending question can no longer park a
    completed step as a zombie (loop 7e4b).
    """

    captured_for_step: bool = False


@dataclass(frozen=True, slots=True)
class StepWaveQueued:
    """Ready steps waiting for a later execute batch (`max_parallel_steps` cap)."""

    steps: tuple[StepAction, ...]


@dataclass(frozen=True, slots=True)
class StepClarificationPause:
    """A step paused on a clarification interrupt and awaits the user.

    Yielded instead of the step's `StepExecutionRecord` so the drain loops can
    stop scheduling: a paused step is not consumed by the DAG, so re-dispatching
    it would replay the same unanswered interrupt forever. The station routes to
    `await_clarification` once `execute()` returns.
    """

    step_id: str
    # IG-843: the paused segment's execution record. The station persists it as
    # a `StepNode.pause_executions` snapshot so the resumed segment's close
    # assessment can weigh the accumulated work instead of only the answer
    # echo (loop 9ed4: a 263-tool segment closed as "only an ask_user answer").
    paused_result: StepExecutionRecord | None = None


# Step completion reason code: the per-step tool call budget stopped the
# stream before the step reached its natural end. Carried on
# `StepCompletionReport.reason` and the station-emitted completion payloads;
# also the outcome-dict flag key set by the executor for the same diagnostic.
TOOL_BUDGET_EXHAUSTED = "tool_budget_exhausted"


@dataclass(frozen=True, slots=True)
class StepCompletionReport:
    """Display-only step completion summary for TUI cognition cards (no ledger write).

    All text fields are clipped to `_CONTENT_CAP` at construction so every
    downstream consumer (TUI, events, summaries) sees bounded content.
    """

    step_id: str
    summary: str
    iteration: int = 0
    last_agent_message: str = ""
    """Final assistant text recorded for the step (ledger AI content), clipped
    to `_LAST_AGENT_MESSAGE_DISPLAY_CAP` chars for display.

    Empty when the step produced no assistant text. Display-only; the ledger
    pair itself is written separately by `_append_step_ledger_pair`.
    """

    reason: str | None = None
    """Diagnostic reason code for the completion; `TOOL_BUDGET_EXHAUSTED` when
    the per-step tool call budget cut the stream short, `None` otherwise.
    """

    def __post_init__(self) -> None:
        if len(self.summary) > _CONTENT_CAP:
            object.__setattr__(self, "summary", self.summary[:_CONTENT_CAP])
        if len(self.last_agent_message) > _LAST_AGENT_MESSAGE_DISPLAY_CAP:
            object.__setattr__(
                self,
                "last_agent_message",
                self.last_agent_message[:_LAST_AGENT_MESSAGE_DISPLAY_CAP],
            )


@dataclass(frozen=True, slots=True)
class StepWaveStart:
    """Marks the start of a bounded execute batch (`max_parallel_steps` cap).

    Emitted before a wave runs so UIs can show only actively executing steps as
    `running`; overflow ready steps are announced via :class:`StepWaveQueued`.
    """

    steps: tuple[StepAction, ...]


@dataclass(frozen=True, slots=True)
class StepRetryNotice:
    """Live in-execution retry signal for one step (display-only, no ledger write).

    Emitted by the executor's per-step retry loop right before the backoff
    sleep, so UIs can render `retry 2/5` on the still-running step card.
    """

    step_id: str
    attempt: int
    """1-based index of the attempt that just failed."""

    max_attempts: int
    """Total attempts allowed including the first one."""

    error_preview: str = ""
    prior_tool_calls: int = 0
    prior_duration_ms: int = 0
    next_backoff_ms: int = 0
    context_percentage_consumed: float = 0.0
    """Fraction (0..1) of the context window occupied by the failed attempt's
    own context; 0 when not measured."""


@dataclass(slots=True)
class _ParallelStepDone:
    """Sentinel placed on the parallel live-event queue when one step finishes."""

    step_id: str
    payload: _ExecuteStepResult | BaseException


def no_tool_succeeded(outcomes: list[ToolOutcome]) -> bool:
    """Return True when no tool outcome succeeded.

    An empty outcome list means the step produced zero tool calls — the model
    either failed before emitting any tool call or produced only text. In both
    cases nothing succeeded, so this returns `True`. This prevents a
    model-failure (e.g. blocked API key → `RuntimeError("all models in pool
    failed")`) from being swallowed as a successful empty step that the DAG
    re-dispatches indefinitely.
    """
    if not outcomes:
        return True
    return all(o.has_error for o in outcomes)


def _first_tool_error(outcomes: list[ToolOutcome]) -> str:
    """Return the first tool error preview from outcome metadata."""
    for outcome in outcomes:
        if outcome.has_error:
            preview = outcome.error_preview
            if preview:
                return preview[:200]
            return f"{outcome.tool_name or 'tool'} failed"
    return "Tool execution error"


_ParallelLiveQueueItem = StreamEvent | _ParallelStepDone | StepRetryNotice


def _fan_out_event(
    events: list[StreamEvent],
    event: StreamEvent,
    live_event_queue: asyncio.Queue[_ParallelLiveQueueItem] | None,
) -> None:
    """Fan out a stream chunk to the live TUI queue or retain it on the step result.

    Production parallel execute always sets `live_event_queue`; the returned
    `_ExecuteStepResult.events` list is not re-yielded in that path. Retain
    events only when no live queue is configured (unit tests, direct callers).
    """
    if live_event_queue is not None:
        live_event_queue.put_nowait(event)
    else:
        events.append(event)


def gather_slot(gather_results: list[Any], index: int) -> Any:
    """Return one parallel-wave result slot, or `None` when missing."""
    if index >= len(gather_results):
        return None
    return gather_results[index]


def gather_failed(raw: Any) -> bool:
    """True when a parallel wave slot has no usable :class:`_ExecuteStepResult`."""
    return raw is None or isinstance(raw, BaseException)


__all__ = [
    "_DELEGATE_FINAL_PER_TASK_CAP",
    "_CONTENT_CAP",
    "_LAST_AGENT_MESSAGE_DISPLAY_CAP",
    "_ExecuteStepResult",
    "_StreamCollectChunk",
    "ToolOutcome",
    "_first_tool_error",
    "TOOL_BUDGET_EXHAUSTED",
    "no_tool_succeeded",
    "_PendingInterruptFetch",
    "_StepCaptureState",
    "_ParallelStepDone",
    "_ParallelLiveQueueItem",
    "_TUPLE_LEN",
    "StreamEvent",
    "StepResumeRouting",
    "StepCompletionReport",
    "StepClarificationPause",
    "StepRetryNotice",
    "StepWaveQueued",
    "StepWaveStart",
    "_fan_out_event",
    "gather_failed",
    "gather_slot",
]
