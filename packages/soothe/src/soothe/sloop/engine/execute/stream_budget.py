"""Per-step Act-stream budget counters and repeat-cycle breaker helpers.

Split out of the executor god-file: the mutable per-stream budget state,
the structural tool-args key the repeat breaker compares with, the cycle
detection it trips on, and the budget-charge arithmetic live here as pure
state + pure functions.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from soothe.config.constants import DEFAULT_MAX_TOOL_CALLS_PER_STEP

# Tools exempt from the identical-repeat circuit breaker. `write_todos` is a
# control-plane meta-tool that may legitimately repeat while the model
# re-plans its todo list mid-step.
_IDENTICAL_REPEAT_EXEMPT: frozenset[str] = frozenset({"write_todos"})

# Repr length above which an identical-repeat breaker argument value collapses
# to a blake2b digest, so `write_file`-sized arguments never allocate huge
# signature strings on the per-tool-result hot path.
_ARG_KEY_HASH_CHARS = 256

# Longest call-cycle period the repetition breaker recognizes; a model
# oscillating between distinct calls never repeats one call consecutively.
_MAX_REPEAT_CYCLE_PERIOD = 4

# One recorded tool call: tool name, structural args key, full args.
ToolCallEntry = tuple[str, tuple[tuple[str, str], ...], dict[str, Any]]


@dataclass
class _ActStreamBudget:
    """Mutable counters for a single CoreAgent stream.

    Attributes:
        max_subagent_tasks_per_wave: Cap on root-level `task` completions
            (0 = unlimited).
        max_tool_calls_per_step: Cap on tool results charged to the budget
            (0 = unlimited).
        subagent_task_completions: Root-level `task` completions this wave.
        tool_call_count: Tool results charged against the budget (main, or
            main + subgraph when subgraph counting is enabled).
        cut_pending_tool_calls: Snapshot of unanswered tool-call ids taken
            when the stream stops mid-turn (budget trip, repeat trip,
            watchdog) — attached to the step outcome for diagnostics.
        hit_subagent_cap / hit_tool_budget / hit_identical_repeat: Trip
            flags read by the step collector.
    """

    max_subagent_tasks_per_wave: int = 0
    max_tool_calls_per_step: int = DEFAULT_MAX_TOOL_CALLS_PER_STEP
    subagent_task_completions: int = 0
    tool_call_count: int = 0
    hit_subagent_cap: bool = False
    hit_tool_budget: bool = False
    hit_identical_repeat: bool = False
    cut_pending_tool_calls: list[str] = field(default_factory=list)


def budgeted_tool_call_count(
    main_tool_call_count: int, subgraph_tool_call_count: int, count_subgraph: bool
) -> int:
    """Total tool results charged against the per-step budget.

    Subgraph (subagent / compiled-subgraph) tool results count only when
    `count_subgraph` is on; the exemption exists for delegation-heavy plans
    where the main budget must stay decoupled from subagent implementation
    depth.
    """
    return main_tool_call_count + (subgraph_tool_call_count if count_subgraph else 0)


def _stable_tool_args_key(args: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Return a stable structural key for identical-repeat breaker comparisons.

    Keys are ``(name, repr)`` pairs sorted by argument name; values whose repr
    exceeds ``_ARG_KEY_HASH_CHARS`` collapse to a ``#blake2b`` digest prefix.
    Collisions are ruled out by the full-args comparison the breaker performs
    on every key match.

    Args:
        args: Logged tool-call arguments (JSON primitives).

    Returns:
        Hashable key comparing equal iff the argument names and value reprs
        (or digests) are identical.
    """

    def value_key(value: Any) -> str:
        text = repr(value)
        if len(text) > _ARG_KEY_HASH_CHARS:
            digest = hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=8).hexdigest()
            return f"#{digest}"
        return text

    return tuple((str(name), value_key(value)) for name, value in sorted(args.items()))


def detect_repeat_cycle(
    history: Sequence[ToolCallEntry],
    *,
    threshold: int,
    max_period: int = _MAX_REPEAT_CYCLE_PERIOD,
) -> int:
    """Return the period of a call cycle repeating `threshold` times at the tail.

    Period 1 is the consecutive-identical case; longer periods catch a model
    oscillating between a few distinct calls.

    Args:
        history: Recent non-exempt tool calls, oldest first.
        threshold: Repetitions of one cycle required to trip.
        max_period: Longest cycle period considered.

    Returns:
        The detected period, or 0 when the tail is not a repeating cycle.
    """
    for period in range(1, max_period + 1):
        span = period * threshold
        if len(history) < span:
            break
        tail = list(history)[-span:]
        block = tail[:period]
        if all(tail[i : i + period] == block for i in range(period, span, period)):
            return period
    return 0
