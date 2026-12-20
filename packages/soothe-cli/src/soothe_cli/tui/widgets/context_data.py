"""Shared helpers for the /context modal (goal DAG, ledger, token usage).

Dual-mode support: detects autopilot loops (bound rail + step DAG) and
loads step/rail flow state via the daemon's CE query endpoints. The daemon's
history RPC only returns completed goal segments, so the active goal and its
step DAG are derived from the live card tail plus the execution-state plan.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from soothe_cli.display.error_text import condense_error_text
from soothe_cli.display.step_phases import PAUSED_STEP_PHASE
from soothe_cli.display.text_preview import preview_line
from soothe_cli.runtime.state.session_stats import format_token_count
from soothe_cli.runtime.token_usage import fetch_conversation_token_count

logger = logging.getLogger(__name__)

LoadTokenSnapshotFn = Callable[[], Awaitable["TokenUsageSnapshot"]]

LEDGER_MESSAGE_LIMIT = 40
"""Max abbreviated ledger messages kept for the /context ledger view."""

__all__ = [
    "AutopilotContext",
    "CONTEXT_REFRESH_DEFAULT_S",
    "CONTEXT_REFRESH_MAX_S",
    "CONTEXT_REFRESH_MIN_S",
    "ContextViewState",
    "GlobalContextSnapshot",
    "LEDGER_MESSAGE_LIMIT",
    "LedgerMessage",
    "LedgerSnapshot",
    "LoadTokenSnapshotFn",
    "LoopContextSnapshot",
    "LoopViewSnapshot",
    "RailFlowState",
    "StepDagNode",
    "StepDagSnapshot",
    "TokenUsageSnapshot",
    "VIEW_TERMINAL_GOAL_STATUSES",
    "apply_context_key",
    "derive_live_context",
    "detect_autopilot_mode",
    "filter_goals_for_view",
    "filter_step_dags_for_view",
    "format_token_usage",
    "load_autopilot_context",
    "load_ce_goals",
    "load_global_context",
    "load_ledger_snapshot",
    "load_loop_context",
    "load_step_dag_snapshot",
    "load_token_usage_snapshot",
    "summarize_goal_statuses",
]


@dataclass(frozen=True, slots=True)
class TokenUsageSnapshot:
    """Token usage fields shown in the context modal."""

    context_tokens: int
    approximate: bool = False
    conv_tokens: int | None = None
    model_name: str | None = None
    context_limit: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0


async def load_token_usage_snapshot(
    *,
    context_tokens: int,
    approximate: bool = False,
    loop_id: str | None,
    daemon_session: Any,
    model_name: str | None = None,
    context_limit: int | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
) -> TokenUsageSnapshot:
    """Build the token snapshot shown in the context modal."""
    conv_tokens: int | None = None
    if loop_id and daemon_session is not None:
        conv_tokens = await fetch_conversation_token_count(daemon_session, loop_id)

    effective_tokens = context_tokens
    effective_approximate = approximate
    if effective_tokens <= 0 and conv_tokens:
        effective_tokens = conv_tokens
        effective_approximate = True

    return TokenUsageSnapshot(
        context_tokens=effective_tokens,
        approximate=effective_approximate,
        conv_tokens=conv_tokens,
        model_name=model_name,
        context_limit=context_limit,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_creation_tokens=cache_creation_tokens,
    )


def _relationship_ids(raw: Any) -> list[str]:
    """Normalize a CE relationship field into a list of node ids."""
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if isinstance(raw, dict):
        return [str(value) for key, value in raw.items() if str(key).strip() and str(value).strip()]
    if isinstance(raw, Iterable) and not isinstance(raw, (str, bytes)):
        return [str(value) for value in raw if str(value).strip()]
    return []


def _goal_viewer_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a daemon goal snapshot (or CE-shaped dict) for the DAG panel.

    Preserves `step_outcomes` and `plan_summary` so autopilot detection
    and step DAG rendering can access them without a second RPC round-trip.
    """
    goal_id = str(raw.get("id") or raw.get("goal_id") or "").strip()
    description = str(raw.get("description") or raw.get("goal_text") or "").strip()
    status = str(raw.get("status") or "unknown").strip() or "unknown"
    normalized: dict[str, Any] = {
        "id": goal_id or "?",
        "goal_id": goal_id or "?",
        "description": description,
        "goal_text": description,
        "status": status,
        "depends_on": _relationship_ids(raw.get("depends_on")),
        "informs": _relationship_ids(raw.get("informs")),
        "conflicts_with": _relationship_ids(raw.get("conflicts_with")),
        "parent_id": str(raw.get("parent_id") or "").strip(),
    }
    step_outcomes = raw.get("step_outcomes")
    if isinstance(step_outcomes, list):
        normalized["step_outcomes"] = step_outcomes
    plan_summary = raw.get("plan_summary")
    if plan_summary is not None:
        normalized["plan_summary"] = plan_summary
    return normalized


async def _fetch_loop_history(loop_id: str, daemon_session: Any) -> Any:
    """Fetch loop history once, returning None when unavailable."""
    raw_loop_id = str(loop_id or "").strip()
    if not raw_loop_id or raw_loop_id == "unknown" or daemon_session is None:
        return None
    fetch = getattr(daemon_session, "fetch_loop_history", None)
    if not callable(fetch):
        return None
    try:
        return await fetch(raw_loop_id)
    except Exception:
        logger.debug("Failed to load loop history for %s", raw_loop_id, exc_info=True)
        return None


async def load_ce_goals(
    loop_id: str,
    daemon_session: Any = None,
    *,
    history: Any = None,
) -> list[dict[str, Any]]:
    """Load completed goals for `loop_id` via the daemon session (history RPC).

    Prefers Context Engine-shaped fields when present; otherwise maps snapshots
    (`goal_id` / `goal_text`). Relationship edges are only shown when the
    daemon includes them. The active goal is derived separately by
    `derive_live_context` because completed segments exclude it.
    """
    if history is None:
        history = await _fetch_loop_history(loop_id, daemon_session)
    goals_raw = getattr(history, "goals", None)
    if not isinstance(goals_raw, list):
        return []
    return [_goal_viewer_dict(item) for item in goals_raw if isinstance(item, dict)]


_LIVE_STEP_PHASE_TO_STATUS: dict[str, str] = {
    "pending": "pending",
    PAUSED_STEP_PHASE: "pending",
    "queued": "pending",
    "running": "active",
    "done": "completed",
    "error": "failed",
    "interrupted": "failed",
}


def _live_step_nodes(rows: list[dict[str, Any]]) -> list[StepDagNode]:
    """Derive step nodes from the live tail's goal-tree and step-progress cards."""
    steps: dict[str, StepDagNode] = {}

    for card in rows:
        raw = card.get("cognition_goal_snapshot_json")
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            snapshot = json.loads(raw)
        except (TypeError, ValueError):
            logger.debug("Failed to parse live goal tree snapshot", exc_info=True)
            continue
        if not isinstance(snapshot, dict):
            continue
        for item in snapshot.get("steps") or []:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("id") or "").strip()
            if not sid:
                continue
            phase = str(item.get("phase") or "pending")
            status = _LIVE_STEP_PHASE_TO_STATUS.get(phase, "pending")
            if phase == "done" and item.get("success") is False:
                status = "failed"
            deps_raw = item.get("dependencies")
            deps = (
                tuple(str(d) for d in deps_raw if str(d).strip())
                if isinstance(deps_raw, (list, tuple))
                else ()
            )
            steps[sid] = StepDagNode(
                id=sid,
                description=_truncate_step_description(str(item.get("description") or "")),
                status=status,
                dependencies=deps,
                execution_summary=condense_error_text(str(item.get("summary") or "")),
            )

    for card in rows:
        if str(card.get("type") or "") != "step_progress":
            continue
        sid = str(card.get("step_progress_id") or "").strip()
        if not sid:
            continue
        phase = str(card.get("step_progress_phase") or "pending")
        status = _LIVE_STEP_PHASE_TO_STATUS.get(phase, "pending")
        if phase in ("success", "error") and card.get("step_success") is False:
            status = "failed"
        elif phase == "success":
            status = "completed"
        elif phase == "error":
            status = "failed"
        desc = str(card.get("step_progress_description") or "")
        existing = steps.get(sid)
        steps[sid] = StepDagNode(
            id=sid,
            description=_truncate_step_description(
                desc or (existing.description if existing else "")
            ),
            status=status,
            dependencies=existing.dependencies if existing else (),
            execution_summary=condense_error_text(str(card.get("step_summary") or "")),
        )

    return list(steps.values())


def _live_goal_text(rows: list[dict[str, Any]]) -> str:
    """Read the active goal text from the newest live goal-tree snapshot."""
    for card in reversed(rows):
        raw = card.get("cognition_goal_snapshot_json")
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            snapshot = json.loads(raw)
        except (TypeError, ValueError):
            logger.debug("Failed to parse live goal tree snapshot", exc_info=True)
            continue
        if isinstance(snapshot, dict):
            text = str(snapshot.get("goal") or "").strip()
            if text:
                return _truncate_step_description(text)
    for card in rows:
        if str(card.get("type") or "") == "user":
            text = str(card.get("content") or "").strip()
            if text:
                return _truncate_step_description(text)
    return ""


def derive_live_context(
    history: Any,
    execution_state: Any = None,
    *,
    loop_id: str = "",
) -> tuple[list[dict[str, Any]], list[StepDagSnapshot]]:
    """Derive the active goal and its step DAG from the live card tail.

    The daemon's history RPC exposes only completed goal segments; the goal
    currently executing lives in `live_cards`. Goal-tree snapshots, step
    progress cards, and the execution-state plan supply the step DAG.

    Args:
        history: `loop_history_fetch` response with `live_cards`.
        execution_state: Optional `loop_execution_state_fetch` response.
        loop_id: Loop id used to synthesize a stable live goal id.

    Returns:
        A `(goals, step_dags)` pair; both empty when no live activity exists.
    """
    if history is None:
        return [], []
    live_raw = getattr(history, "live_cards", None)
    rows = [c for c in live_raw if isinstance(c, dict)] if isinstance(live_raw, list) else []
    if not rows:
        return [], []

    goal_text = _live_goal_text(rows)
    steps = _live_step_nodes(rows)
    if not steps:
        steps = _normalize_plan_steps(getattr(execution_state, "plan", None))
    if not goal_text and not steps:
        return [], []

    goal_id = f"{loop_id}_live" if loop_id else "live"
    status = str(getattr(execution_state, "status", None) or "active").strip() or "active"
    if status in ("idle", "unknown", "final"):
        status = "active"
    goal = _goal_viewer_dict(
        {
            "id": goal_id,
            "goal_text": goal_text or "Executing goal",
            "status": status,
            "step_outcomes": [
                {
                    "id": s.id,
                    "description": s.description,
                    "status": s.status,
                    "dependencies": list(s.dependencies),
                    "execution": s.execution_summary,
                }
                for s in steps
            ],
            "plan_summary": goal_text or None,
        }
    )
    dag = StepDagSnapshot(
        goal_id=goal_id,
        goal_description=goal_text or "Executing goal",
        goal_status=status,
        steps=steps,
        steps_completed=sum(1 for s in steps if s.status == "completed"),
        steps_total=len(steps),
        plan_summary=goal_text or None,
    )
    return [goal], [dag]


@dataclass(frozen=True, slots=True)
class LedgerMessage:
    """One abbreviated message row from the Context Engine ledger.

    Attributes:
    id: Message identifier from the display card.
    kind: Display card type (user, assistant, tool, step_progress, ...).
    status: Tool/step status when the card carries one; empty otherwise.
    goal_id: Id of the goal segment containing the message.
    live: Whether the message belongs to the uncommitted live tail.
    preview: Single-line abbreviated content preview.
    """

    id: str
    kind: str
    status: str
    goal_id: str
    live: bool
    preview: str


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    """Abbreviated ledger view for one loop.

    Attributes:
    messages: Most recent abbreviated messages, capped at `LEDGER_MESSAGE_LIMIT`.
    total: Total card count before capping.
    goal_count: Number of committed goal segments in the ledger.
    live_count: Number of cards in the live (uncommitted) tail.
    """

    messages: list[LedgerMessage] = field(default_factory=list)
    total: int = 0
    goal_count: int = 0
    live_count: int = 0


def _card_preview(card: dict[str, Any]) -> str:
    """Build a one-line abbreviated preview for a display card."""
    text = str(card.get("content") or "")
    if not text.strip():
        text = str(card.get("step_progress_description") or card.get("step_summary") or "")
    if not text.strip():
        text = str(card.get("tool_name") or card.get("skill_name") or "")
    if not text.strip() and card.get("tool_args"):
        text = str(card["tool_args"])
    return preview_line(text, max_chars=90, ellipsis="...")


def _ledger_message(card: dict[str, Any], *, goal_id: str, live: bool) -> LedgerMessage:
    """Normalize one display card dict into an abbreviated ledger row."""
    status = str(
        card.get("tool_status")
        or card.get("step_progress_phase")
        or card.get("cognition_plan_status")
        or ""
    )
    return LedgerMessage(
        id=str(card.get("id") or "?"),
        kind=str(card.get("type") or "unknown"),
        status=status,
        goal_id=goal_id,
        live=live,
        preview=_card_preview(card),
    )


async def load_ledger_snapshot(
    loop_id: str,
    daemon_session: Any = None,
    *,
    history: Any = None,
) -> LedgerSnapshot:
    """Load the abbreviated Context Engine ledger for `loop_id`.

    Reads goal-segment display cards and the live card tail from the loop
    history RPC, keeping the most recent messages for the viewer.

    Args:
        loop_id: Current loop id.
        daemon_session: Active daemon session for the history RPC.
        history: Pre-fetched history response, avoiding a redundant RPC.

    Returns:
        Ledger snapshot with capped recent messages and segment counts.
    """
    if history is None:
        history = await _fetch_loop_history(loop_id, daemon_session)
    if history is None:
        return LedgerSnapshot()

    rows: list[LedgerMessage] = []
    goals_raw = getattr(history, "goals", None)
    goals = [g for g in goals_raw if isinstance(g, dict)] if isinstance(goals_raw, list) else []
    for goal in goals:
        gid = str(goal.get("goal_id") or goal.get("id") or "?")
        cards = goal.get("display_cards")
        if not isinstance(cards, list):
            continue
        rows.extend(
            _ledger_message(c, goal_id=gid, live=False) for c in cards if isinstance(c, dict)
        )

    live_raw = getattr(history, "live_cards", None)
    live_cards = [c for c in live_raw if isinstance(c, dict)] if isinstance(live_raw, list) else []
    rows.extend(_ledger_message(c, goal_id="live", live=True) for c in live_cards)

    return LedgerSnapshot(
        messages=rows[-LEDGER_MESSAGE_LIMIT:],
        total=len(rows),
        goal_count=len(goals),
        live_count=len(live_cards),
    )


def format_token_usage(snapshot: TokenUsageSnapshot) -> str:
    """Render token usage lines for the context modal."""
    count = snapshot.context_tokens
    model_name = (snapshot.model_name or "").strip()
    context_limit = snapshot.context_limit
    suffix = "+" if snapshot.approximate else ""
    in_count = snapshot.input_tokens
    out_count = snapshot.output_tokens

    if count <= 0:
        parts: list[str] = ["No token usage yet"]
        if context_limit is not None:
            parts.append(f"{format_token_count(context_limit)} token context window")
        if model_name:
            parts.append(model_name)
        return " · ".join(parts)

    formatted = format_token_count(count)
    usage = f"{formatted}{suffix} tokens used this loop"
    if in_count > 0 or out_count > 0:
        usage += f" (↑{format_token_count(in_count)} · ↓{format_token_count(out_count)})"
    cache_parts: list[str] = []
    if snapshot.cache_read_tokens > 0:
        cache_parts.append(f"cache read {format_token_count(snapshot.cache_read_tokens)}")
    if snapshot.cache_creation_tokens > 0:
        cache_parts.append(f"cache write {format_token_count(snapshot.cache_creation_tokens)}")
    if cache_parts:
        usage += f" · {' · '.join(cache_parts)}"

    msg = f"{usage} · {model_name}" if model_name else usage

    if context_limit is not None:
        limit_str = format_token_count(context_limit)
        msg += f"\n├ Context window: {limit_str} tokens"

    conv_tokens = snapshot.conv_tokens
    if conv_tokens is not None:
        conv_str = format_token_count(conv_tokens)
        conv_unit = " tokens" if conv_tokens < 1000 else ""  # noqa: PLR2004
        msg += f"\n└ Conversation (est.): ~{conv_str}{conv_unit}"
    return msg


def summarize_goal_statuses(goals: list[dict[str, Any]]) -> tuple[int, dict[str, int]]:
    """Return total goal count and per-status tallies."""
    counts: dict[str, int] = {}
    for goal in goals:
        status = str(goal.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return len(goals), counts


# ── Autopilot dual-mode support ────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class StepDagNode:
    """One step in a goal's step DAG, normalized for display.

    Attributes:
    id: Step identifier (may be abbreviated for compact display).
    description: Truncated step description.
    status: Step status string (pending, active, completed, failed, etc.).
    dependencies: Tuple of step IDs this step depends on.
    kind: Step kind (action, eval, ask_user, etc.) when available.
    execution_summary: Brief execution record text when the step has run.
    """

    id: str
    description: str
    status: str
    dependencies: tuple[str, ...] = ()
    kind: str = ""
    execution_summary: str = ""


@dataclass(frozen=True, slots=True)
class StepDagSnapshot:
    """Step DAG snapshot for a single goal.

    Attributes:
    goal_id: Goal identifier owning this step DAG.
    goal_description: Truncated goal description.
    goal_status: Goal status string.
    steps: Normalized step nodes (may be empty pre-decomposition).
    steps_completed: Count of completed steps.
    steps_total: Total step count.
    plan_summary: Optional plan summary text when the daemon provides one.
    """

    goal_id: str
    goal_description: str
    goal_status: str
    steps: list[StepDagNode] = field(default_factory=list)
    steps_completed: int = 0
    steps_total: int = 0
    plan_summary: str | None = None


@dataclass(frozen=True, slots=True)
class RailFlowState:
    """Rail flow state derived from loop channel values.

    Attributes:
    rail_id: Bound rail identifier when a rail is active.
    current_phase: Current execution phase label when derivable.
    last_fired_rules: Recently fired rail rule identifiers.
    wave_index: Current fan-out wave index (None when not a fan-out rail).
    feedback_round: Current feedback round for find→optimize→verify rails.
    acceptance_met: Whether acceptance criteria have been met.
    """

    rail_id: str | None = None
    current_phase: str | None = None
    last_fired_rules: tuple[str, ...] = ()
    wave_index: int | None = None
    feedback_round: int | None = None
    acceptance_met: bool = False


@dataclass(frozen=True, slots=True)
class AutopilotContext:
    """Aggregated autopilot-mode context for the viewer.

    Attributes:
    step_dags: Step DAG snapshots, one per goal with steps.
    rail_flow: Rail flow state (all-None when no rail is bound).
    progress_text: Human-readable progress summary line.
    active_runner: Whether a live runner task is bound to the loop.
    """

    step_dags: list[StepDagSnapshot] = field(default_factory=list)
    rail_flow: RailFlowState = field(default_factory=RailFlowState)
    progress_text: str = ""
    active_runner: bool | None = None


def _truncate_step_description(value: str, *, max_len: int = 80) -> str:
    """Truncate step description to `max_len` chars with ellipsis."""
    return preview_line(value, max_chars=max_len, ellipsis="...")


def _normalize_step_outcomes(
    raw_outcomes: list[dict[str, Any]] | None,
) -> list[StepDagNode]:
    """Normalize daemon `step_outcomes` list into display step nodes.

    Args:
    raw_outcomes: List of step outcome dicts from the goal display snapshot.

    Returns:
    List of normalized StepDagNode objects (empty when input is None/empty).
    """
    if not isinstance(raw_outcomes, list) or not raw_outcomes:
        return []
    nodes: list[StepDagNode] = []
    for item in raw_outcomes:
        if not isinstance(item, dict):
            continue
        step_id = str(item.get("id") or item.get("step_id") or "?")
        desc = _truncate_step_description(str(item.get("description") or ""))
        status = str(item.get("status") or "unknown")
        deps_raw = item.get("dependencies") or item.get("depends_on") or []
        deps = (
            tuple(str(d) for d in deps_raw if isinstance(d, (str, int)))
            if isinstance(deps_raw, list)
            else ()
        )
        kind = str(item.get("kind") or "")
        exec_raw = item.get("execution") or item.get("execution_summary")
        exec_text = str(exec_raw) if exec_raw else ""
        if len(exec_text) > 120:
            exec_text = exec_text[:117] + "..."
        nodes.append(
            StepDagNode(
                id=step_id,
                description=desc,
                status=status,
                dependencies=deps,
                kind=kind,
                execution_summary=exec_text,
            )
        )
    return nodes


def _normalize_plan_steps(plan: Any) -> list[StepDagNode]:
    """Normalize a plan object (from execution state) into step nodes.

    The daemon's `fetch_execution_state` returns a `plan` that may be a
    list of step dicts, a dict with a `steps` key, or a structured plan
    object. This handles all shapes defensively.

    Args:
    plan: Raw plan value from execution state RPC.

    Returns:
    List of normalized StepDagNode objects (empty when plan is None/empty).
    """
    if plan is None:
        return []
    steps_raw: list[dict[str, Any]] = []
    if isinstance(plan, list):
        steps_raw = [s for s in plan if isinstance(s, dict)]
    elif isinstance(plan, dict):
        inner = plan.get("steps") or plan.get("plan_steps") or plan.get("nodes")
        if isinstance(inner, list):
            steps_raw = [s for s in inner if isinstance(s, dict)]
        elif isinstance(plan, dict) and plan.get("id"):
            steps_raw = [plan]
    return _normalize_step_outcomes(steps_raw)


def detect_autopilot_mode(
    goals: list[dict[str, Any]],
    execution_state: Any = None,
) -> bool:
    """Detect whether the current loop is autopilot-mode.

    A loop is autopilot-mode when at least one goal has step outcomes
    (a decomposed step DAG) or a plan summary, or when the execution
    state carries a non-empty plan with step data.

    Args:
    goals: Normalized goal dicts from `load_ce_goals`.
    execution_state: Optional SimpleNamespace from `fetch_execution_state`.

    Returns:
    True when the loop shows autopilot-mode characteristics.
    """
    for goal in goals:
        step_outcomes = goal.get("step_outcomes")
        if isinstance(step_outcomes, list) and step_outcomes:
            return True
        plan_summary = goal.get("plan_summary")
        if plan_summary is not None and str(plan_summary).strip():
            return True
    if execution_state is not None:
        plan = getattr(execution_state, "plan", None)
        if plan is not None:
            if isinstance(plan, list) and plan:
                return True
            if isinstance(plan, dict):
                steps = plan.get("steps")
                if isinstance(steps, dict) and steps.get("nodes"):
                    return True
                if isinstance(steps, list) and steps:
                    return True
                if plan.get("id"):
                    return True
    return False


def _build_step_dag_from_goal(goal: dict[str, Any]) -> StepDagSnapshot:
    """Build a step DAG snapshot from a single goal dict.

    Reads `step_outcomes` and `plan_summary` from the normalized goal.
    Returns a zero-step snapshot when the goal has not been decomposed.

    Args:
    goal: Normalized goal dict from `load_ce_goals`.

    Returns:
    StepDagSnapshot for this goal (steps may be empty pre-decomposition).
    """
    goal_id = str(goal.get("goal_id") or goal.get("id") or "?")
    goal_desc = _truncate_step_description(
        str(goal.get("goal_text") or goal.get("description") or "")
    )
    goal_status = str(goal.get("status") or "unknown")

    step_outcomes_raw = goal.get("step_outcomes")
    steps = _normalize_step_outcomes(
        step_outcomes_raw if isinstance(step_outcomes_raw, list) else None
    )

    plan_summary_raw = goal.get("plan_summary")
    plan_summary = str(plan_summary_raw).strip() if plan_summary_raw else None

    steps_total = len(steps)
    steps_completed = sum(1 for s in steps if s.status == "completed")

    return StepDagSnapshot(
        goal_id=goal_id,
        goal_description=goal_desc,
        goal_status=goal_status,
        steps=steps,
        steps_completed=steps_completed,
        steps_total=steps_total,
        plan_summary=plan_summary,
    )


def load_step_dag_snapshot(
    goals: list[dict[str, Any]],
    execution_state: Any = None,
) -> list[StepDagSnapshot]:
    """Build step DAG snapshots from goal history and execution state.

    Combines frozen goal display snapshots (step_outcomes / plan_summary)
    with the live execution state plan for the currently running goal.

    Args:
    goals: Raw goal dicts from the daemon loop history response.
    execution_state: Optional SimpleNamespace from `fetch_execution_state`.

    Returns:
    List of StepDagSnapshot, one per goal that has step data. May be
    empty when no goals have steps (pre-decomposition or non-autopilot).
    """
    snapshots: list[StepDagSnapshot] = []
    live_steps = (
        _normalize_plan_steps(getattr(execution_state, "plan", None)) if execution_state else []
    )

    for goal in goals:
        snapshot = _build_step_dag_from_goal(goal)

        if (
            snapshot.steps_total == 0
            and live_steps
            and snapshot.goal_status in ("active", "running")
        ):
            snapshot = StepDagSnapshot(
                goal_id=snapshot.goal_id,
                goal_description=snapshot.goal_description,
                goal_status=snapshot.goal_status,
                steps=live_steps,
                steps_completed=sum(1 for s in live_steps if s.status == "completed"),
                steps_total=len(live_steps),
                plan_summary=snapshot.plan_summary,
            )

        if snapshot.steps_total == 0 and snapshot.plan_summary is None:
            continue

        snapshots.append(snapshot)
    return snapshots


def _extract_rail_flow_from_state(values: dict[str, Any]) -> RailFlowState:
    """Derive rail flow state from StrangeLoop channel values.

    Args:
    values: Full channel-value dict from `aget_loop_state`.

    Returns:
    RailFlowState with rail_id, phase, fired rules, and wave metadata.
    """
    rail_id = values.get("rail_id") or values.get("bound_rail_id")
    rail_id_str = str(rail_id) if rail_id else None

    phase = values.get("current_phase") or values.get("phase")
    phase_str = str(phase).strip() if phase else None

    fired_raw = values.get("last_fired_rules") or values.get("fired_rules")
    fired: tuple[str, ...] = ()
    if isinstance(fired_raw, list):
        fired = tuple(
            str(r.get("rule_id") or r) if isinstance(r, dict) else str(r)
            for r in fired_raw[-6:]
            if str(r).strip()
        )

    wave_index = values.get("wave_index")
    wave_int = int(wave_index) if isinstance(wave_index, (int, float)) and wave_index >= 0 else None

    feedback_raw = values.get("feedback_round")
    feedback_int = (
        int(feedback_raw) if isinstance(feedback_raw, (int, float)) and feedback_raw >= 0 else None
    )

    acceptance = values.get("acceptance_met")
    acceptance_bool = bool(acceptance) if isinstance(acceptance, bool) else False

    return RailFlowState(
        rail_id=rail_id_str,
        current_phase=phase_str,
        last_fired_rules=fired,
        wave_index=wave_int,
        feedback_round=feedback_int,
        acceptance_met=acceptance_bool,
    )


async def _fetch_execution_state_safe(loop_id: str, daemon_session: Any) -> Any:
    """Fetch execution state, returning None on failure.

    Args:
    loop_id: Loop ID.
    daemon_session: Daemon session with `fetch_execution_state`.

    Returns:
    Execution state SimpleNamespace or None.
    """
    if daemon_session is None:
        return None
    fetch = getattr(daemon_session, "fetch_execution_state", None)
    if not callable(fetch):
        return None
    try:
        return await fetch(loop_id)
    except Exception:
        logger.debug("fetch_execution_state failed for %s", loop_id, exc_info=True)
        return None


async def _load_rail_flow(loop_id: str, daemon_session: Any) -> RailFlowState:
    """Load rail flow state from the loop's StrangeLoop channels.

    Falls back to an empty `RailFlowState` when the daemon does not
    expose loop state or the rail is unbound.

    Args:
    loop_id: Loop ID.
    daemon_session: Daemon session with `aget_loop_state`.

    Returns:
    Rail flow state (possibly with None fields).
    """
    if daemon_session is None:
        return RailFlowState()
    fetch = getattr(daemon_session, "aget_loop_state", None)
    if not callable(fetch):
        return RailFlowState()
    try:
        state = await fetch(loop_id)
    except Exception:
        logger.debug("aget_loop_state failed for %s", loop_id, exc_info=True)
        return RailFlowState()
    values = getattr(state, "values", None)
    if not isinstance(values, dict):
        return RailFlowState()
    return _extract_rail_flow_from_state(values)


@dataclass(frozen=True, slots=True)
class LoopViewSnapshot:
    """Everything the /context loop view needs from one refresh."""

    goals: list[dict[str, Any]]
    step_dags: list[StepDagSnapshot]
    ledger: LedgerSnapshot
    autopilot: AutopilotContext | None


async def load_loop_context(loop_id: str, daemon_session: Any) -> LoopViewSnapshot:
    """Load the loop's goals, step DAGs, ledger, and autopilot context.

    Merges completed goal segments from the history RPC with the active goal
    derived from the live card tail. Step DAGs come from frozen goal snapshots
    plus the live derivation; rail flow and execution state come from their
    dedicated RPCs.

    Args:
        loop_id: Current loop ID.
        daemon_session: Active daemon session for RPC calls.

    Returns:
        Aggregated snapshot for the loop view.
    """
    history = await _fetch_loop_history(loop_id, daemon_session)
    exec_state = await _fetch_execution_state_safe(loop_id, daemon_session)
    goals = await load_ce_goals(loop_id, daemon_session, history=history)
    ledger = await load_ledger_snapshot(loop_id, daemon_session, history=history)
    live_goals, live_dags = derive_live_context(history, exec_state, loop_id=loop_id)
    goals = [*goals, *live_goals]

    frozen_dags = load_step_dag_snapshot(goals, exec_state)
    dag_by_goal = {dag.goal_id: dag for dag in frozen_dags}
    for dag in live_dags:
        dag_by_goal[dag.goal_id] = dag
    step_dags = list(dag_by_goal.values())
    rail_flow = await _load_rail_flow(loop_id, daemon_session)
    autopilot = await load_autopilot_context(
        loop_id,
        daemon_session,
        goals=goals,
        step_dags=step_dags,
        rail_flow=rail_flow,
        execution_state=exec_state,
    )
    return LoopViewSnapshot(goals=goals, step_dags=step_dags, ledger=ledger, autopilot=autopilot)


async def load_autopilot_context(
    loop_id: str,
    daemon_session: Any,
    *,
    goals: list[dict[str, Any]] | None = None,
    step_dags: list[StepDagSnapshot] | None = None,
    rail_flow: RailFlowState | None = None,
    execution_state: Any = None,
) -> AutopilotContext | None:
    """Build the autopilot context for the viewer.

    Args:
        loop_id: Current loop ID.
        daemon_session: Active daemon session for RPC calls.
        goals: Pre-loaded goals (avoids a redundant fetch when available).
        step_dags: Pre-loaded step DAG snapshots.
        rail_flow: Pre-loaded rail flow state.
        execution_state: Pre-loaded execution state snapshot.

    Returns:
        Autopilot context, or None when not autopilot-mode.
    """
    if goals is None:
        snapshot = await load_loop_context(loop_id, daemon_session)
        return snapshot.autopilot
    if execution_state is None:
        execution_state = await _fetch_execution_state_safe(loop_id, daemon_session)
    step_dags = (
        step_dags if step_dags is not None else load_step_dag_snapshot(goals, execution_state)
    )
    rail_flow = (
        rail_flow if rail_flow is not None else await _load_rail_flow(loop_id, daemon_session)
    )
    if not detect_autopilot_mode(goals, execution_state) and not step_dags:
        return None

    total_steps = sum(d.steps_total for d in step_dags)
    completed_steps = sum(d.steps_completed for d in step_dags)
    iteration = getattr(execution_state, "iteration", 0) if execution_state else 0
    status = getattr(execution_state, "status", None) if execution_state else None
    active_runner = getattr(execution_state, "active_runner", None) if execution_state else None

    parts: list[str] = []
    if status:
        parts.append(str(status))
    if total_steps > 0:
        parts.append(f"Steps: {completed_steps}/{total_steps}")
    if iteration:
        parts.append(f"Iteration: {iteration}")
    progress_text = " · ".join(parts) if parts else "Initializing…"

    return AutopilotContext(
        step_dags=step_dags,
        rail_flow=rail_flow,
        progress_text=progress_text,
        active_runner=active_runner,
    )


# ── Interactive view state (ported from autopilot `top` keymaps) ─────────


VIEW_TERMINAL_GOAL_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})
"""Goal statuses the active-only view (default) omits; ``a`` restores them."""

CONTEXT_REFRESH_MIN_S = 0.2
CONTEXT_REFRESH_MAX_S = 10.0
CONTEXT_REFRESH_DEFAULT_S = 1.0
CONTEXT_REFRESH_STEP_S = 0.5


@dataclass(slots=True)
class ContextViewState:
    """Interactive view flags for the ``/context`` screen.

    Ported from the autopilot ``top`` keymap and adapted to the per-loop
    rail-native viewer; ``show_loops`` toggles the rail-flow panel.
    """

    include_terminal: bool = False
    steps_mode: Literal["off", "active", "all"] = "active"
    show_loops: bool = True
    interval: float = CONTEXT_REFRESH_DEFAULT_S
    force_refresh: bool = False


def _bump_interval(value: float, *, faster: bool) -> float:
    """Nudge the refresh interval by one step within the clamped range."""
    delta = -CONTEXT_REFRESH_STEP_S if faster else CONTEXT_REFRESH_STEP_S
    return round(max(CONTEXT_REFRESH_MIN_S, min(CONTEXT_REFRESH_MAX_S, value + delta)), 1)


def apply_context_key(state: ContextViewState, key: str) -> None:
    """Apply a toggle key (``a``/``s``/``l``/``d``/``+``/``-``/``space``).

    Mirrors the autopilot ``top`` toggle keys. Scrolling and the
    quit/help keys are handled by the Textual screen, not this state.
    """
    if key == "a":
        state.include_terminal = not state.include_terminal
        state.force_refresh = True
        return
    if key == "s":
        modes: tuple[Literal["off", "active", "all"], ...] = ("off", "active", "all")
        state.steps_mode = modes[(modes.index(state.steps_mode) + 1) % len(modes)]
        return
    if key == "l":
        state.show_loops = not state.show_loops
        return
    if key == "d":
        if state.steps_mode != "off" and state.show_loops:
            state.steps_mode = "off"
            state.show_loops = False
        elif state.steps_mode == "off" and not state.show_loops:
            state.steps_mode = "all"
            state.show_loops = False
        else:
            state.steps_mode = "all"
            state.show_loops = True
        return
    if key in {"+", "="}:
        state.interval = _bump_interval(state.interval, faster=True)
        return
    if key in {"-", "_"}:
        state.interval = _bump_interval(state.interval, faster=False)
        return
    if key == "space":
        state.force_refresh = True


def filter_goals_for_view(
    goals: list[dict[str, Any]],
    *,
    include_terminal: bool,
) -> list[dict[str, Any]]:
    """Drop terminal goals unless ``include_terminal`` (the ``a`` toggle)."""
    if include_terminal:
        return list(goals)
    return [
        g
        for g in goals
        if str(g.get("status") or "pending").lower() not in VIEW_TERMINAL_GOAL_STATUSES
    ]


def filter_step_dags_for_view(
    step_dags: list[StepDagSnapshot],
    *,
    include_terminal: bool,
) -> list[StepDagSnapshot]:
    """Drop step DAGs whose goal is terminal unless ``include_terminal``.

    Per-step visibility (off/active/all) is applied by the panel renderer.
    """
    if include_terminal:
        return list(step_dags)
    return [
        dag
        for dag in step_dags
        if str(dag.goal_status or "pending").lower() not in VIEW_TERMINAL_GOAL_STATUSES
    ]


# ── Global top snapshot (all loops/goals/steps) ───────────────────────


GLOBAL_LOOP_DETAIL_LIMIT = 12
"""Max loops whose goal/step detail is fetched for the global view (caps RPC fan-out)."""


@dataclass(slots=True)
class LoopContextSnapshot:
    """One loop's slice for the global top forest."""

    loop_id: str
    status: str
    live: bool
    prompt: str
    updated: str
    goals: list[dict[str, Any]] = field(default_factory=list)
    step_dags: list[StepDagSnapshot] = field(default_factory=list)
    goals_total: int = 0


@dataclass(slots=True)
class GlobalContextSnapshot:
    """Aggregated global context for the ``/context`` top dashboard."""

    loops: list[LoopContextSnapshot] = field(default_factory=list)
    loops_total: int = 0
    loops_active: int = 0
    goals_total: int = 0
    goals_by_status: dict[str, int] = field(default_factory=dict)
    steps_total: int = 0
    steps_completed: int = 0


async def load_global_context(
    daemon_session: Any,
    *,
    limit: int = GLOBAL_LOOP_DETAIL_LIMIT,
) -> GlobalContextSnapshot:
    """Build a global snapshot across recent loops.

    Enumerates loops via ``list_loops`` then fetches each loop's goal
    history to derive goal + step detail. Failed fetches still appear as
    metadata-only rows; counts reflect only the detailed loops.
    """
    from soothe_cli.loops.sessions import list_loops_via_daemon_rpc

    if daemon_session is None:
        return GlobalContextSnapshot()

    try:
        loops_meta = await list_loops_via_daemon_rpc(daemon_session, limit=limit, sort_by="updated")
    except Exception:
        logger.debug("list_loops failed for global context", exc_info=True)
        loops_meta = []

    items: list[LoopContextSnapshot] = []
    goals_by_status: dict[str, int] = {}
    goals_total = steps_total = steps_completed = 0
    loops_active = 0

    for meta in loops_meta:
        loop_id = str(meta.get("loop_id") or "")
        if not loop_id:
            continue
        status = str(meta.get("status") or "unknown")
        live = bool(meta.get("live"))
        if live:
            loops_active += 1
        prompt = str(meta.get("prompt") or meta.get("topic") or "")
        updated = str(meta.get("updated") or "")

        try:
            goals = await load_ce_goals(loop_id, daemon_session)
        except Exception:
            logger.debug("goal history failed for %s", loop_id, exc_info=True)
            goals = []
        step_dags = load_step_dag_snapshot(goals, None)

        for goal in goals:
            gstatus = str(goal.get("status") or "unknown")
            goals_by_status[gstatus] = goals_by_status.get(gstatus, 0) + 1
        for dag in step_dags:
            steps_total += dag.steps_total
            steps_completed += dag.steps_completed
        goals_total += len(goals)

        items.append(
            LoopContextSnapshot(
                loop_id=loop_id,
                status=status,
                live=live,
                prompt=prompt,
                updated=updated,
                goals=goals,
                step_dags=step_dags,
                goals_total=len(goals),
            )
        )

    return GlobalContextSnapshot(
        loops=items,
        loops_total=len(items),
        loops_active=loops_active,
        goals_total=goals_total,
        goals_by_status=goals_by_status,
        steps_total=steps_total,
        steps_completed=steps_completed,
    )
