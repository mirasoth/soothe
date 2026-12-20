"""Context Engine — unified context management for goals, steps, and projection."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from soothe.context.ledger import LedgerManager
from soothe.context.models import (
    GoalNode,
    GoalStatus,
    GoalStepDAG,
    GoalStepDAGSnapshot,
    StepDAG,
    StepExecution,
    StepNode,
    StepStatusEvent,
)
from soothe.utils.text_preview import goal_description_for_log

logger = logging.getLogger(__name__)

_CE_STATUS_EVENT_CAP = 64
"""Bound the per-goal status-event ring so persisted DAGs stay small."""


# ── Goal lifecycle state machine ─────────────────────────────────────────
# Source state → set of valid target states.
# Terminal states (completed, failed, cancelled) have no outgoing transitions
# (idempotent re-application is handled before validation).
# Any non-terminal state may transition to any terminal state since lifecycle
# operations (complete, cancel, fail) must be able to terminate a goal from any
# live state.
VALID_GOAL_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset(
        {
            "active",
            "completed",
            "failed",
            "suspended",
            "blocked",
            "cancelled",
            "awaiting_clarification",
        }
    ),
    "active": frozenset(
        {
            "completed",
            "failed",
            "suspended",
            "blocked",
            "cancelled",
            "pending",
            "awaiting_clarification",
        }
    ),
    "completed": frozenset(),  # terminal
    "failed": frozenset({"pending"}),  # retry
    "suspended": frozenset({"pending", "completed", "failed", "cancelled"}),
    "blocked": frozenset({"pending", "completed", "failed", "cancelled"}),
    "validated": frozenset({"completed", "failed", "cancelled"}),
    "awaiting_clarification": frozenset({"pending", "completed", "failed", "cancelled"}),
    # interrupt resume may re-queue a cancelled mid-goal attempt.
    "cancelled": frozenset({"pending"}),
}


class InvalidGoalTransitionError(ValueError):
    """Raised when a goal lifecycle transition is not permitted by the state machine."""


def _validate_transition(goal_id: str, from_status: str, to_status: str) -> None:
    """Validate a goal lifecycle transition against the state machine."""
    valid = VALID_GOAL_TRANSITIONS.get(from_status, frozenset())
    if to_status not in valid:
        raise InvalidGoalTransitionError(
            f"Goal {goal_id} cannot transition from '{from_status}' to '{to_status}'"
        )


_MESSAGE_TYPES: dict[str, type[BaseMessage]] = {
    "AIMessage": AIMessage,
    "HumanMessage": HumanMessage,
    "SystemMessage": SystemMessage,
    "ToolMessage": ToolMessage,
    "AIMessageChunk": AIMessageChunk,
}

# Loop subtypes are imported lazily in ``_reconstruct_message`` to avoid a
# module-level import cycle (``sloop.utils.messages`` imports from ``sloop``).
_LOOP_MESSAGE_TYPE_NAMES: frozenset[str] = frozenset(
    {"LoopHumanMessage", "LoopAIMessage", "LoopAIMessageChunk"}
)


def _loop_message_type(type_name: str) -> type[BaseMessage] | None:
    """Resolve a Loop* message type lazily (avoids a sloop import cycle)."""
    from soothe.sloop.utils.messages import (
        LoopAIMessage,
        LoopAIMessageChunk,
        LoopHumanMessage,
    )

    return {
        "LoopHumanMessage": LoopHumanMessage,
        "LoopAIMessage": LoopAIMessage,
        "LoopAIMessageChunk": LoopAIMessageChunk,
    }.get(type_name)


def _reconstruct_message(type_name: str, data: dict[str, Any]) -> BaseMessage | None:
    """Reconstruct a BaseMessage from a serialized dict."""
    cls = _MESSAGE_TYPES.get(type_name)
    if cls is None and type_name in _LOOP_MESSAGE_TYPE_NAMES:
        cls = _loop_message_type(type_name)
    if cls is None:
        logger.warning("Unknown message type %s, skipping", type_name)
        return None
    try:
        return cls.model_validate(data)
    except Exception:
        content = data.get("content", "")
        logger.warning("Failed to reconstruct %s, using content-only fallback", type_name)
        return cls(content=content)


def _step_execution_detail(execution: StepExecution) -> dict[str, Any]:
    """Return the small diagnostic payload stored on a terminal step event."""
    return {
        "tool_call_count": execution.tool_call_count,
        "duration_ms": execution.duration_ms,
        "hit_tool_budget": execution.hit_tool_budget,
        "hit_subagent_cap": execution.hit_subagent_cap,
        "hit_identical_repeat": execution.hit_identical_repeat,
        "retry_attempt": execution.retry_attempt,
        "recovered_by_retry": execution.recovered_by_retry,
        "error": execution.error,
    }


def _normalize_ledger_entry(
    entry_data: dict[str, Any],
) -> tuple[str, dict[str, Any], str | None]:
    """Normalize persisted ledger rows to the current `_msg_type` wire shape.

    Pre- rows stored `type`, `content`, and `phase` only. They are
    upgraded on read so `load()` uses a single reconstruction path.
    """
    entry = dict(entry_data)
    if "_msg_type" in entry:
        msg_type_name = str(entry.pop("_msg_type"))
        phase = entry.pop("_phase", None)
        return msg_type_name, entry, phase

    msg_type_name = str(entry.pop("type", "HumanMessage"))
    phase = entry.pop("phase", None)
    content = entry.pop("content", "")
    return msg_type_name, {"content": content}, phase


class ContextEngine:
    """Unified context management for goals, steps, and the message ledger.

    Composes GoalStepDAG, LedgerManager, and a pluggable persistence backend
    into a single interface.

    Args:
        persistence: Persistence backend. Defaults to an in-memory SQLite
            instance suitable for tests; production code should supply an
            explicit backend (SQLite or pgsql).
    """

    def __init__(
        self,
        persistence: Any | None = None,
    ) -> None:
        """Initialize the ContextEngine with an optional persistence backend."""
        if persistence is None:
            from soothe.context.store_sqlite import (
                SqliteContextPersistence,
            )

            persistence = SqliteContextPersistence(loop_id="default", db_path=Path(":memory:"))

        self._dag = GoalStepDAG()
        self._ledger = LedgerManager()
        self._persistence = persistence
        self._persist_fail_count = 0
        self._save_dirty = False
        self.execute_ai_ledger_max_tokens: int = 0

        # Planning helpers (RFC-624 Phase 3c)
        from soothe.context.planning_goal_planner import GoalPlanningSubengine
        from soothe.context.planning_scheduling import GoalScheduler, PlanningFacade
        from soothe.context.planning_step_planner import StepPlanningSubengine

        self._step_planner = StepPlanningSubengine(self._dag)
        self._goal_planner = GoalPlanningSubengine(self._dag)
        self._scheduler = GoalScheduler(self._dag)
        self._planning_facade = PlanningFacade(
            step=self._step_planner,
            goal=self._goal_planner,
            scheduler=self._scheduler,
        )

    def _rebind_planning_subengines(self) -> None:
        """Rebind planning sub-engines to the current DAG instance.

        Called after `load()` replaces `self._dag` with a persisted instance.
        The sub-engines hold a reference to the DAG at construction time;
        replacing `self._dag` without rebinding leaves them pointing to an
        orphan DAG that doesn't contain newly created goals.
        """
        from soothe.context.planning_goal_planner import GoalPlanningSubengine
        from soothe.context.planning_scheduling import GoalScheduler, PlanningFacade
        from soothe.context.planning_step_planner import StepPlanningSubengine

        self._step_planner = StepPlanningSubengine(self._dag)
        self._goal_planner = GoalPlanningSubengine(self._dag)
        self._scheduler = GoalScheduler(self._dag)
        self._planning_facade = PlanningFacade(
            step=self._step_planner,
            goal=self._goal_planner,
            scheduler=self._scheduler,
        )
        logger.debug(
            "Rebound planning sub-engines to DAG (goals=%d)",
            len(self._dag.goals),
        )

    # ── Public read API ──────────────────────────────────────────

    def get_dag_snapshot(self) -> GoalStepDAGSnapshot:
        """Return a serializable snapshot of the full GoalStepDAG."""
        return self._dag.snapshot()

    def get_step_dag(self, goal_id: str) -> StepDAG | None:
        """Return the StepDAG for a goal (None if goal not found)."""
        goal = self._dag.get_goal(goal_id)
        return goal.steps if goal else None

    def get_all_goals(self) -> list[GoalNode]:
        """Return all goals in the DAG."""
        return list(self._dag.goals.values())

    def get_goal_sync(self, goal_id: str) -> GoalNode | None:
        """Synchronous goal lookup (in-memory, no I/O)."""
        return self._dag.get_goal(goal_id)

    def get_ledger_entries(
        self, phases: list[str] | None = None
    ) -> list[tuple[BaseMessage, str | None]]:
        """Return (message, phase) tuples, optionally filtered by phase."""
        return self._ledger.entries(phases)

    @property
    def ledger(self) -> LedgerManager:
        """Access the underlying LedgerManager for sync operations."""
        return self._ledger

    @property
    def planning(self):
        """Access the planning submodule (step, goal, scheduler)."""
        return self._planning_facade

    # ── Goal management ──────────────────────────────────────────

    async def create_goal(
        self,
        description: str,
        *,
        priority: int = 50,
        parent_id: str | None = None,
        depends_on: list[str] | None = None,
        generating_reasoning: str | None = None,
        source: str = "user",
        max_iterations: int = 0,
        **kwargs: Any,
    ) -> GoalNode:
        """Create a new goal and add it to the DAG.

        Args:
            description: Human-readable goal text.
            priority: Scheduling priority (0-100).
            parent_id: Optional parent goal ID.
            depends_on: Hard dependency goal IDs.
            generating_reasoning: Reasoning that produced this goal.
            source: Origin of the goal.
            max_iterations: Maximum loop iterations for this goal.

        Returns:
            The created GoalNode.

        Raises:
            ValueError: If depth limit exceeded or parent not found.
        """
        # Filter None values from kwargs to avoid validation errors on list fields
        filtered_kwargs = {k: v for k, v in kwargs.items() if v is not None}
        goal = GoalNode(
            description=description,
            priority=priority,
            parent_id=parent_id,
            depends_on=depends_on or [],
            generating_reasoning=generating_reasoning,
            source=source,
            max_iterations=max_iterations,
            **filtered_kwargs,
        )
        self._dag.add_goal(goal)
        await self._record_status_event(goal.id, kind="goal_created", status=goal.status)
        logger.info(
            'Created goal %s: "%s" (priority=%d)',
            goal.id,
            goal_description_for_log(description),
            priority,
        )
        return goal

    async def get_goal(self, goal_id: str) -> GoalNode | None:
        """Return a goal by ID, or `None` if not found."""
        return self._dag.get_goal(goal_id)

    async def list_goals(self, status: str | None = None) -> list[GoalNode]:
        """List goals, optionally filtered by status."""
        if status:
            return [g for g in self._dag.goals.values() if g.status == status]
        return list(self._dag.goals.values())

    async def activate_goal(self, goal_id: str, loop_id: str | None = None) -> None:
        """Transition a goal from pending to active.

        Args:
            goal_id: Goal to activate.
            loop_id: Optional loop_id to assign.

        Raises:
            ValueError: If goal not found or not in pending state.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            msg = f"Goal {goal_id} not found"
            raise ValueError(msg)
        if goal.status != "pending":
            msg = f"Goal {goal_id} is {goal.status}, expected pending"
            raise ValueError(msg)
        now = datetime.now(UTC)
        goal.status = "active"
        goal.assigned_loop_id = loop_id
        goal.started_at = now
        goal.updated_at = now
        await self._record_status_event(goal_id, kind="goal_activated", status="active")
        logger.info("Activated goal %s (loop_id=%s)", goal_id, loop_id)

    async def complete_goal(self, goal_id: str) -> None:
        """Transition goal to completed (terminal).

        Validates the transition through the state machine.  Already-completed
        goals are a no-op (idempotent).
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            msg = f"Goal {goal_id} not found"
            raise ValueError(msg)
        if goal.status == "completed":
            return  # idempotent
        _validate_transition(goal_id, goal.status, "completed")
        self._dag.complete_goal(goal_id)
        await self._record_status_event(goal_id, kind="goal_completed", status="completed")
        logger.info("Completed goal %s", goal_id)

    async def fail_goal(
        self,
        goal_id: str,
        error: str | None = None,
        *,
        evidence: Any | None = None,
    ) -> None:
        """Transition goal to failed.

        Validates the transition through the state machine.  Already-failed
        goals are a no-op (idempotent).

        Args:
            goal_id: Goal to fail.
            error: Error message string.
            evidence: Optional evidence bundle for structured failure info.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return  # nothing to fail
        if goal.status == "failed":
            return  # idempotent
        error_msg = error or (evidence.narrative if evidence else "unknown error")
        _validate_transition(goal_id, goal.status, "failed")
        self._dag.fail_goal(goal_id, error_msg)
        await self._record_status_event(
            goal_id, kind="goal_failed", status="failed", detail={"error": error_msg}
        )
        logger.info("Failed goal %s: %s", goal_id, error_msg)

    async def suspend_goal(self, goal_id: str, reason: str) -> None:
        """Transition goal to suspended.  Idempotent for already-suspended goals."""
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return  # nothing to suspend
        if goal.status == "suspended":
            return  # idempotent
        _validate_transition(goal_id, goal.status, "suspended")
        self._dag.suspend_goal(goal_id, reason)
        await self._record_status_event(
            goal_id, kind="goal_suspended", status="suspended", detail={"reason": reason}
        )
        logger.info("Suspended goal %s: %s", goal_id, reason)

    async def cancel_goal(self, goal_id: str, *, reason: str = "user_cancelled") -> None:
        """Transition goal to cancelled (terminal state).

        Validates the transition through the state machine.  Already-cancelled
        goals are a no-op (idempotent).

        Args:
            goal_id: Goal to cancel.
            reason: Cancellation reason for logging/events.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return  # nothing to cancel
        if goal.status == "cancelled":
            return  # idempotent
        _validate_transition(goal_id, goal.status, "cancelled")
        self._dag.cancel_goal(goal_id)
        await self._record_status_event(
            goal_id, kind="goal_cancelled", status="cancelled", detail={"reason": reason}
        )
        logger.info("Cancelled goal %s: %s", goal_id, reason)

    def collect_subtree_ids(self, root_id: str) -> list[str]:
        """Return `root_id` and descendants (deepest-first). See GoalStepDAG."""
        return self._dag.collect_subtree_ids(root_id)

    async def block_goal(self, goal_id: str) -> None:
        """Transition goal to blocked."""
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return  # nothing to block
        if goal.status == "blocked":
            return  # idempotent
        _validate_transition(goal_id, goal.status, "blocked")
        self._dag.block_goal(goal_id)
        await self._record_status_event(goal_id, kind="goal_blocked", status="blocked")
        logger.info("Blocked goal %s", goal_id)

    async def unblock_goal(self, goal_id: str) -> None:
        """Transition goal from blocked back to pending."""
        self._dag.unblock_goal(goal_id)
        await self._record_status_event(goal_id, kind="goal_unblocked", status="pending")
        logger.info("Unblocked goal %s", goal_id)

    async def finalize_goal(self, goal_id: str, *, status: str = "completed") -> None:
        """Finalize a goal: set terminal status and reset per-goal mutable state.

        Unlike `complete_goal` which only sets status, finalize also
        accumulates duration/tokens from steps and clears per-goal
        execution state while preserving the step DAG for projection.

        Validates the transition through the state machine.  If the goal is
        already in the target terminal status, the per-goal state is still
        reset but no transition error is raised.

        Args:
            goal_id: Goal to finalize.
            status: Terminal status (`"completed"` or `"failed"`).
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return
        if goal.status != status:
            _validate_transition(goal_id, goal.status, status)
        # Duration/tokens already accumulated incrementally in complete_step/fail_step
        goal.status = status
        goal.updated_at = datetime.now(UTC)
        await self._record_status_event(goal_id, kind="goal_finalized", status=status)
        logger.info("Finalized goal %s (status=%s)", goal_id, status)

    def record_action(self, goal_id: str, action: str) -> None:
        """Append an action description to the goal's action history."""
        goal = self._dag.get_goal(goal_id)
        if goal is not None:
            goal.action_history.append(action)

    def increment_iteration(self, goal_id: str) -> int:
        """Increment the iteration count for a goal.

        Called by `record_iteration` after each iteration checkpoint is persisted.
        Returns the new iteration value.

        Args:
            goal_id: Goal whose iteration to increment.

        Returns:
            New iteration_count value (after increment).
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            logger.warning("increment_iteration called on missing goal %s", goal_id)
            return 0
        goal.iteration_count += 1
        goal.touch()
        return goal.iteration_count

    def get_iteration(self, goal_id: str) -> int:
        """Get current iteration count for a goal.

        Args:
            goal_id: Goal to query.

        Returns:
            Current iteration_count, or 0 if goal not found.
        """
        goal = self._dag.get_goal(goal_id)
        return goal.iteration_count if goal is not None else 0

    def set_previous_plan(self, goal_id: str, plan: Any) -> None:
        """Store the previous plan result on the goal node."""
        goal = self._dag.get_goal(goal_id)
        if goal is not None:
            goal.previous_plan = plan.model_dump(mode="json")

    def set_last_assessment(
        self,
        goal_id: str,
        assessment: Any,
        *,
        iteration: int,
    ) -> None:
        """Overwrite per-goal assess audit snapshot."""
        goal = self._dag.get_goal(goal_id)
        if goal is not None:
            goal.last_assessment = assessment.model_dump(mode="json")
            goal.last_assessment_iteration = iteration
            goal.touch()

    def set_last_gap_analysis(
        self,
        goal_id: str,
        gap: Any,
        *,
        iteration: int,
    ) -> None:
        """Overwrite per-goal gap analysis audit snapshot."""
        goal = self._dag.get_goal(goal_id)
        if goal is not None:
            goal.last_gap_analysis = gap.model_dump(mode="json")
            goal.touch()
            _ = iteration

    # ── RFC-625: Monitor-required methods ────────────────────────────────

    async def remove_goal(self, goal_id: str) -> bool:
        """Remove a goal from the DAG. Validates no dependents.

        Returns True if removed, False if goal not found or has dependents.
        """
        return self._dag.remove_goal(goal_id)

    async def merge_goals(
        self, goal_ids: list[str], merged_description: str, merged_id: str | None = None
    ) -> GoalNode | None:
        """Merge multiple goals into a single consolidated goal.

        Preserves union of dependencies, informs, and findings.
        Returns new merged goal, or None if any goal not found.
        """
        return self._dag.merge_goals(goal_ids, merged_description, merged_id)

    def is_dag_complete(self) -> bool:
        """Check if all goals in DAG are in terminal states."""
        return self._dag.is_dag_complete()

    def get_goals_by_status(self, status: GoalStatus | None = None) -> list[GoalNode]:
        """Filter goals by status (None = all goals)."""
        return self._dag.get_goals_by_status(status)

    def get_goal_dependents(self, goal_id: str) -> list[str]:
        """Get all goal IDs that depend on this goal."""
        return self._dag.get_goal_dependents(goal_id)

    async def update_dependencies(self, goal_id: str, depends_on: list[str]) -> None:
        """Update goal dependencies (for mode switch flattening)."""
        self._dag.update_dependencies(goal_id, depends_on)

    # ── Scheduler methods (RFC-222, RFC-625) ────────────────────────────────

    def peek_ready_goals(self, limit: int = 1) -> list[GoalNode]:
        """Return ready candidates without mutation (read-only).

        Delegates to GoalStepDAG.peek_ready_goals for scheduler
        capacity planning. Goals are eligible when:
        - status == "pending"
        - all dependencies in TERMINAL_STATES
        - no conflicts_with goals are active

        Args:
            limit: Max goals to return.

        Returns:
            List of ready GoalNodes, sorted by (-priority, created_at).
        """
        return self._scheduler.peek_ready_goals(limit)

    def claim_goal(self, goal_id: str, loop_id: str | None = None) -> GoalNode | None:
        """Atomically transition goal to active (dispatch claim).

        Used by the daemon scheduler after peek_ready_goals selected a
        candidate and a loop was assigned. Re-checks conflicts at
        claim time to prevent race conditions. The transition is in-memory
        authoritative; its status event and DAG persistence converge at the
        next `save_if_dirty()` / `save()` boundary (the graph-node wrapper
        flushes after every station).

        Args:
            goal_id: Goal to claim.
            loop_id: Optional loop_id to stamp on the goal.

        Returns:
            GoalNode if claimed, None if ineligible or conflict appeared.
        """
        goal = self._scheduler.claim_goal(goal_id, loop_id=loop_id)
        if goal is not None:
            self._append_status_event(
                goal_id, kind="goal_claimed", status="active", detail={"loop_id": loop_id}
            )
            self.defer_save()
        return goal

    # ── RFC-204 report-commit / send-back methods ───────────────────────────

    async def commit_goal_report(
        self,
        goal_id: str,
        report: dict[str, Any],
    ) -> int:
        """Upsert `GoalNode.report` and bump `report_revision`.

        Autopilot judgment MUST read from the committed report after this call.
        Idempotent content writes still bump the revision so each loop-end
        yields a distinct `(goal_id, report_revision)` judgment key.

        Args:
            goal_id: Goal receiving the StrangeLoop ledger report.
            report: Serializable report dict (outcome, summary, findings, …).

        Returns:
            New `report_revision` after the commit.

        Raises:
            KeyError: If goal not found.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            raise KeyError(f"Goal {goal_id} not found")
        goal.report = dict(report)
        goal.report_revision = int(goal.report_revision or 0) + 1
        goal.updated_at = datetime.now(UTC)
        logger.info(
            "Committed goal report %s revision=%s outcome=%s",
            goal_id,
            goal.report_revision,
            (report.get("outcome") if isinstance(report, dict) else None),
        )
        return goal.report_revision

    async def send_back_goal(self, goal_id: str, reason: str = "") -> GoalNode:
        """Return goal to pending after report-commit rejection.

        Increments send_back_count. When budget is exhausted, transitions to
        `failed` so host recovery (LoopRail / monitor / engine health) can
        act — never operator-wait `suspended` (; unifies).

        Args:
            goal_id: Goal to send back.
            reason: Judge reasoning for the send-back.

        Returns:
            The updated GoalNode.

        Raises:
            KeyError: If goal not found.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            raise KeyError(f"Goal {goal_id} not found")

        goal.send_back_count += 1
        if goal.send_back_count >= goal.max_send_backs:
            exhaust_reason = reason or "send_back budget exhausted"
            await self.fail_goal(goal_id, error=exhaust_reason)
            return goal

        # Validate that the goal can transition back to pending.
        _validate_transition(goal_id, goal.status, "pending")
        # Preserve rejection as guidance for the rework attempt.
        if reason.strip():
            self._append_goal_guidance(
                goal,
                f"Send-back: {reason.strip()}",
                source="report_commit_send_back",
            )
        goal.status = "pending"
        goal.assigned_loop_id = None
        goal.updated_at = datetime.now(UTC)
        await self._record_status_event(goal_id, kind="goal_sent_back", status="pending")
        logger.info(
            "Sent goal %s back for rework (send_back %d/%d): %s",
            goal_id,
            goal.send_back_count,
            goal.max_send_backs,
            reason,
        )
        return goal

    def _append_goal_guidance(
        self,
        goal: GoalNode,
        text: str,
        *,
        source: str,
        scope: str = "goal",
    ) -> None:
        """Append guidance if non-empty and not identical to the last entry."""
        cleaned = (text or "").strip()
        if not cleaned:
            return
        if goal.guidance_accumulated:
            last = goal.guidance_accumulated[-1]
            if str(last.get("text") or "").strip() == cleaned:
                return
        goal.guidance_accumulated.append(
            {
                "text": cleaned,
                "timestamp": datetime.now(UTC).isoformat(),
                "scope": scope,
                "source": source,
            }
        )

    async def reactivate_goal(self, goal_id: str) -> GoalNode:
        """Reactivate a suspended/blocked/cancelled goal back to pending.

        Args:
            goal_id: Goal to reactivate.

        Returns:
            The updated GoalNode.

        Raises:
            KeyError: If goal not found.
            ValueError: If goal is not suspended/blocked/cancelled.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            raise KeyError(f"Goal {goal_id} not found")
        if goal.status not in ("suspended", "blocked", "cancelled"):
            raise ValueError(f"Goal {goal_id} is {goal.status}, not suspended/blocked/cancelled")
        _validate_transition(goal_id, goal.status, "pending")
        old = goal.status
        goal.status = "pending"
        goal.send_back_count = 0  # Reset send-back budget
        if old == "cancelled":
            goal.error = None
        goal.suspended_at = None
        goal.updated_at = datetime.now(UTC)
        await self._record_status_event(goal_id, kind="goal_reactivated", status="pending")
        logger.info("Reactivated goal %s (was %s)", goal_id, old)
        return goal

    async def resume_interrupted_goal(
        self, goal_id: str, *, loop_id: str | None = None
    ) -> GoalNode:
        """Bring an interrupted CE goal back to `active` for in-place resume.

        Handles `active` (no-op), `pending`, `suspended`, `blocked`, and
        `cancelled`. Preserves the step DAG so planning continues from
        completed checkpoints.

        Args:
            goal_id: Goal to resume.
            loop_id: StrangeLoop id to re-assign.

        Returns:
            The active GoalNode.

        Raises:
            KeyError: If goal not found.
            ValueError: If goal is in a non-resumable terminal state (completed).
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            raise KeyError(f"Goal {goal_id} not found")
        if goal.status == "active":
            if loop_id is not None:
                goal.assigned_loop_id = loop_id
            return goal
        if goal.status == "completed":
            raise ValueError(f"Goal {goal_id} is completed; cannot resume")
        if goal.status in ("suspended", "blocked", "cancelled"):
            await self.reactivate_goal(goal_id)
        elif goal.status != "pending":
            raise ValueError(f"Goal {goal_id} is {goal.status}; cannot resume")
        await self.activate_goal(goal_id, loop_id=loop_id)
        resumed = self._dag.get_goal(goal_id)
        if resumed is None:
            raise KeyError(f"Goal {goal_id} missing after resume")
        return resumed

    # ── RFC-204 Group C directives ──────────────────────────────────────────

    async def apply_directives(
        self,
        directives: list[Any],  # GoalDirective type
        source_goal_id: str,
    ) -> list[str]:
        """Apply goal directives from GoalCompletionChunk.

        Handles six directive actions:
        - create: Create new goal with parent_id defaulting to source_goal_id
        - adjust_priority: Update goal.priority (clamped to 0-100)
        - add_dependency: Extend goal.depends_on (deduplicated)
        - fail: Transition goal to failed state
        - complete: Transition goal to completed state
        - decompose: Log warning (future work)

        Args:
            directives: List of GoalDirective to apply.
            source_goal_id: Goal that emitted these directives (for parent_id default).

        Returns:
            List of newly created goal IDs.
        """
        created_ids: list[str] = []

        for d in directives:
            try:
                action = getattr(d, "action", None)
                if action == "create":
                    parent = getattr(d, "parent_id", None) or source_goal_id
                    priority = getattr(d, "priority", 50) or 50
                    priority = max(0, min(100, priority))
                    parent_node = self._dag.get_goal(parent) if parent else None
                    inherit_ws = parent_node.workspace if parent_node is not None else None

                    new_goal = await self.create_goal(
                        description=getattr(d, "description", ""),
                        priority=priority,
                        parent_id=parent,
                        depends_on=list(getattr(d, "depends_on", []) or []),
                        workspace=inherit_ws,
                    )
                    created_ids.append(new_goal.id)
                    logger.info(
                        "Directive created goal %s (parent=%s, priority=%d)",
                        new_goal.id,
                        parent,
                        priority,
                    )

                elif action == "adjust_priority":
                    goal_id = getattr(d, "goal_id", None)
                    if goal_id:
                        goal = self._dag.get_goal(goal_id)
                        if goal:
                            new_priority = max(
                                0, min(100, getattr(d, "priority", goal.priority) or goal.priority)
                            )
                            old_priority = goal.priority
                            goal.priority = new_priority
                            goal.updated_at = datetime.now(UTC)
                            logger.info(
                                "Directive adjusted goal %s priority: %d → %d",
                                goal_id,
                                old_priority,
                                new_priority,
                            )

                elif action == "add_dependency":
                    goal_id = getattr(d, "goal_id", None)
                    if goal_id:
                        goal = self._dag.get_goal(goal_id)
                        if goal:
                            new_deps = list(getattr(d, "depends_on", []) or [])
                            for dep_id in new_deps:
                                if dep_id not in goal.depends_on:
                                    goal.depends_on.append(dep_id)
                            goal.updated_at = datetime.now(UTC)
                            logger.info(
                                "Directive added dependencies to goal %s: %s",
                                goal_id,
                                new_deps,
                            )

                elif action == "fail":
                    goal_id = getattr(d, "goal_id", None)
                    if goal_id:
                        await self.fail_goal(
                            goal_id,
                            error=getattr(d, "rationale", "Directive-fail") or "Directive-fail",
                        )
                        logger.info("Directive marked goal %s as failed", goal_id)

                elif action == "complete":
                    goal_id = getattr(d, "goal_id", None)
                    if goal_id:
                        await self.complete_goal(goal_id)
                        logger.info("Directive marked goal %s as completed", goal_id)

                elif action == "decompose":
                    logger.warning(
                        "Directive 'decompose' not implemented (goal %s): %s",
                        getattr(d, "goal_id", ""),
                        getattr(d, "description", ""),
                    )

            except Exception:
                logger.warning(
                    "Directive application failed (action=%s): %s",
                    getattr(d, "action", ""),
                    exc_info=True,
                )

        return created_ids

    # ── RFC-622 clarification ───────────────────────────────────────────────

    async def mark_awaiting_clarification(
        self,
        goal_id: str,
        pending_clarification: dict[str, Any],
        reason: str = "",
    ) -> GoalNode:
        """Pause a goal until out-of-band clarification arrives.

        Args:
            goal_id: Goal to pause.
            pending_clarification: Serialized ClarificationRequest to persist.
            reason: Audit string.

        Returns:
            The updated GoalNode.

        Raises:
            KeyError: If goal not found.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            raise KeyError(f"Goal {goal_id} not found")
        if goal.status == "awaiting_clarification":
            # Idempotent re-park: refresh the pending payload in place.
            goal.pending_clarification = pending_clarification
            goal.updated_at = datetime.now(UTC)
            await self._record_status_event(
                goal_id,
                kind="clarification_park_refreshed",
                status="awaiting_clarification",
                detail={"reason": reason},
            )
            return goal
        _validate_transition(goal_id, goal.status, "awaiting_clarification")
        goal.status = "awaiting_clarification"
        goal.pending_clarification = pending_clarification
        goal.assigned_loop_id = None
        goal.updated_at = datetime.now(UTC)
        await self._record_status_event(
            goal_id,
            kind="clarification_paused",
            status="awaiting_clarification",
            detail={"reason": reason},
        )
        logger.info(
            "[ClarificationRelay] goal %s -> awaiting_clarification: %s",
            goal_id,
            reason,
        )
        return goal

    async def answer_clarification(
        self,
        goal_id: str,
        answers: list[str],
    ) -> GoalNode:
        """Resume goal with clarification answers.

        Clears pending_clarification and transitions back to pending.

        Args:
            goal_id: Goal currently in awaiting_clarification.
            answers: Answers to consume on re-entry.

        Returns:
            The updated GoalNode.

        Raises:
            KeyError: If goal not found.
            ValueError: If goal not awaiting clarification.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            raise KeyError(f"Goal {goal_id} not found")
        if goal.status != "awaiting_clarification":
            raise ValueError(
                f"Goal {goal_id} is not awaiting clarification (status={goal.status!r})"
            )
        pending = goal.pending_clarification or {}
        pending["answers"] = list(answers)
        goal.pending_clarification = pending
        _validate_transition(goal_id, goal.status, "pending")
        goal.status = "pending"
        goal.updated_at = datetime.now(UTC)
        await self._record_status_event(
            goal_id,
            kind="clarification_resumed",
            status="pending",
            detail={"answer_count": len(answers)},
        )
        logger.info(
            "[ClarificationRelay] goal %s clarification answered (%d answers)",
            goal_id,
            len(answers),
        )
        return goal

    # ── RFC-228 guidance ─────────────────────────────────────────────────────

    async def absorb_guidance(
        self,
        goal_id: str,
        guidance_text: str,
        scope: str = "goal",
        *,
        source: str = "user",
    ) -> bool:
        """Absorb guidance from Autopilot cognition / job IPC.

        Accumulates guidance for the next worker dispatch (see Autopilot
        `GoalDispatchContextBundle.operator_guidance`). Does not create goals.

        Args:
            goal_id: Target goal ID.
            guidance_text: Guidance/instruction text.
            scope: "goal" for specific, "job" for root (full DAG).
            source: Provenance tag (`user`, `channel`, or `system`).

        Returns:
            True if absorbed, False if goal not found.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            logger.warning("[Guidance] Goal %s not found", goal_id)
            return False

        cleaned = (guidance_text or "").strip()
        if not cleaned:
            return False

        source_norm = (source or "user").strip() or "user"
        before = len(goal.guidance_accumulated)
        self._append_goal_guidance(
            goal,
            cleaned,
            source=source_norm,
            scope=scope,
        )
        if len(goal.guidance_accumulated) == before:
            # Duplicate of last entry — still treat as absorbed for IPC idempotency.
            return True
        goal.updated_at = datetime.now(UTC)
        logger.info(
            "[Guidance] Absorbed guidance for goal %s (scope=%s source=%s): %s",
            goal_id,
            scope,
            source_norm,
            cleaned[:50],
        )
        return True

    # ── Step management ──────────────────────────────────────────

    async def add_step(self, goal_id: str, step: StepNode) -> None:
        """Add a single step to a goal's StepDAG."""
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            msg = f"Goal {goal_id} not found"
            raise KeyError(msg)
        goal.steps.add_step(step)
        await self._record_status_event(
            goal_id,
            kind="step_added",
            status=step.status,
            step_id=step.id,
        )

    async def add_steps(
        self,
        goal_id: str,
        steps: list[StepNode],
        plan_iteration: int = 0,
    ) -> None:
        """Batch-add steps from a plan result."""
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            msg = f"Goal {goal_id} not found"
            raise KeyError(msg)
        for step in steps:
            step.plan_iteration = plan_iteration
            goal.steps.add_step(step)
            self._append_status_event(
                goal_id,
                kind="step_added",
                status=step.status,
                step_id=step.id,
            )
        # One DAG write per batch; per-step writes multiplied plan commits by N.
        await self._persist_status_now()

    async def activate_step(self, goal_id: str, step_id: str) -> None:
        """Mark a pending step as actively executing (live monitor / top)."""
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return
        if step_id not in goal.steps.nodes:
            return
        before = goal.steps.nodes[step_id].status
        goal.steps.mark_active(step_id)
        goal.updated_at = datetime.now(UTC)
        if goal.steps.nodes[step_id].status != before:
            await self._record_status_event(
                goal_id,
                kind="step_activated",
                status="active",
                step_id=step_id,
            )

    async def complete_step(
        self,
        goal_id: str,
        step_id: str,
        execution: StepExecution,
    ) -> None:
        """Mark a step completed and accumulate its duration/tokens onto the goal."""
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return
        goal.steps.mark_completed(step_id, execution)
        goal.total_duration_ms += execution.duration_ms
        goal.total_tokens_used += execution.tokens_used
        goal.updated_at = datetime.now(UTC)
        await self._record_status_event(
            goal_id,
            kind="step_completed",
            status="completed",
            step_id=step_id,
            detail=_step_execution_detail(execution),
        )

    async def fail_step(
        self,
        goal_id: str,
        step_id: str,
        execution: StepExecution,
    ) -> None:
        """Mark a step failed and accumulate its duration/tokens onto the goal."""
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return
        goal.steps.mark_failed(step_id, execution)
        goal.total_duration_ms += execution.duration_ms
        goal.total_tokens_used += execution.tokens_used
        goal.updated_at = datetime.now(UTC)
        await self._record_status_event(
            goal_id,
            kind="step_failed",
            status="failed",
            step_id=step_id,
            detail=_step_execution_detail(execution),
        )

    async def skip_step(self, goal_id: str, step_id: str) -> None:
        """Skip a pending step."""
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return
        goal.steps.mark_skipped(step_id)
        goal.updated_at = datetime.now(UTC)
        await self._record_status_event(
            goal_id, kind="step_skipped", status="skipped", step_id=step_id
        )
        logger.info("Skipped step %s in goal %s", step_id, goal_id)

    # ── Ledger management ────────────────────────────────────────

    async def record_message(self, message: BaseMessage, phase: str) -> None:
        """Record a message into the ledger under the given phase."""
        self._ledger.record_message(message, phase)

    async def get_ledger(self, phases: list[str] | None = None) -> list[BaseMessage]:
        """Return ledger messages, optionally filtered by phase."""
        return self._ledger.get_messages(phases)

    def _append_status_event(
        self,
        goal_id: str,
        *,
        kind: str,
        status: str,
        step_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Append a bounded status event without awaiting persistence.

        Synchronous status mutators call this and `defer_save()`; the event
        converges at the next save boundary. The ring is bounded so long-running
        goals do not grow the DAG without limit.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None:
            return
        goal.status_events.append(
            StepStatusEvent(
                kind=kind,
                status=status,
                step_id=step_id,
                detail=detail or {},
            )
        )
        if len(goal.status_events) > _CE_STATUS_EVENT_CAP:
            del goal.status_events[:-_CE_STATUS_EVENT_CAP]
        goal.updated_at = datetime.now(UTC)

    async def _record_status_event(
        self,
        goal_id: str,
        *,
        kind: str,
        status: str,
        step_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Append a status event to the goal and persist the DAG immediately.

        Status mutations are in-memory authoritative; a persistence failure is
        logged (non-fatal) and converges on the next `save_if_dirty()`. The event
        ring is bounded so long-running goals do not grow the DAG without limit.
        """
        self._append_status_event(goal_id, kind=kind, status=status, step_id=step_id, detail=detail)
        await self._persist_status_now()

    async def _persist_status_now(self) -> None:
        """Persist the DAG only; status events must not pay the ledger cost."""
        try:
            await self._persistence.save_dag(self._dag)
            self._persist_fail_count = 0
        except Exception:
            self._persist_fail_count += 1
            log = logger.error if self._persist_fail_count >= 3 else logger.warning
            log(
                "Status persistence failed (consecutive=%d)",
                self._persist_fail_count,
                exc_info=True,
            )
            self._save_dirty = True

    async def record_status_event(
        self,
        goal_id: str,
        *,
        kind: str,
        status: str,
        step_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Record a status event for a mutation performed outside CE methods.

        Callers that mutate a CE-owned `StepDAG` directly use this to project
        the transition into the goal's event ring and persist the DAG before
        returning. `status` is the step's post-mutation status.

        Args:
            goal_id: CE goal owning the mutated step.
            kind: Stable event name, e.g. `step_decomposed` or `step_reset`.
            status: Post-mutation status of the step (or goal).
            step_id: Step whose status changed, when applicable.
            detail: Small JSON-serializable diagnostic payload.
        """
        await self._record_status_event(
            goal_id, kind=kind, status=status, step_id=step_id, detail=detail
        )

    async def record_step_progress(
        self,
        goal_id: str,
        step_id: str,
        *,
        kind: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Record a fine-grained in-execution step event without changing status.

        Used for retry notices, tool-budget exhaustion, and clarification pauses
        that precede the terminal `complete_step` / `fail_step` transition. The
        event's status is read from the current step node.

        Args:
            goal_id: CE goal owning the step.
            step_id: Step whose status changed.
            kind: Stable event name, e.g. `step_retry` or `tool_budget_exhausted`.
            detail: Small JSON-serializable diagnostic payload.
        """
        goal = self._dag.get_goal(goal_id)
        if goal is None or step_id not in goal.steps.nodes:
            return
        await self._record_status_event(
            goal_id,
            kind=kind,
            status=goal.steps.nodes[step_id].status,
            step_id=step_id,
            detail=detail,
        )

    # ── Persistence ──────────────────────────────────────────────

    def defer_save(self) -> None:
        """Mark CE state dirty so `save_if_dirty` can flush at a boundary."""
        self._save_dirty = True

    async def save(self) -> None:
        """Persist current DAG and ledger state with full message fidelity."""
        written = await self._persist_now()
        self._save_dirty = not written

    async def save_if_dirty(self) -> bool:
        """Flush a deferred save; return True when a write succeeded."""
        if not self._save_dirty:
            return False
        await self.save()
        return not self._save_dirty

    def persistence_snapshot(self) -> tuple[Any, list[dict[str, Any]]]:
        """Return DAG and ledger payloads for unified goal-boundary persist.

        Per-entry dumps are memoized on the ledger entries, so repeated
        snapshots only serialize newly recorded messages.
        """
        ledger_data: list[dict[str, Any]] = []
        for dump, phase, msg_type in self._ledger.dump_entries():
            dump["_phase"] = phase
            dump["_msg_type"] = msg_type
            ledger_data.append(dump)
        return self._dag, ledger_data

    async def _persist_now(self) -> bool:
        """Write DAG and ledger to the persistence backend.

        Returns:
            True when both writes landed; False when the backend failed (the
            caller keeps the state dirty so a later boundary retries).
        """
        try:
            dag, ledger_data = self.persistence_snapshot()
            await self._persistence.save_dag(dag)
            await self._persistence.save_ledger(ledger_data)
            self._persist_fail_count = 0
        except Exception:
            self._persist_fail_count += 1
            log = logger.error if self._persist_fail_count >= 3 else logger.warning
            log(
                "Persistence save failed (consecutive=%d)",
                self._persist_fail_count,
                exc_info=True,
            )
            return False
        return True

    async def load(self) -> bool:
        """Load persisted state. Returns True if DAG was loaded."""
        try:
            dag = await self._persistence.load_dag()
            if dag is not None:
                self._dag = dag
                # Rebind planning sub-engines to the new DAG instance.
                # The sub-engines hold a reference to the old DAG at construction;
                # without rebinding, they would look up goals in an orphan DAG.
                self._rebind_planning_subengines()
            ledger_data = await self._persistence.load_ledger()
            if ledger_data:
                restored: list[tuple[BaseMessage, str | None]] = []
                for entry_data in ledger_data:
                    msg_type_name, payload, phase = _normalize_ledger_entry(entry_data)
                    msg = _reconstruct_message(msg_type_name, payload)
                    if msg is not None:
                        restored.append((msg, phase or ""))
                self._ledger.restore(restored)
            return dag is not None
        except Exception:
            logger.warning("Persistence load failed", exc_info=True)
            return False

    # ── Recovery ─────────────────────────────────────────────────

    async def recover(self) -> list[str]:
        """Reset goals stuck in 'active' to 'pending' after crash.

        Goals whose `attempts_after_crash` exceeds `max_retries` are
        failed so host recovery can act. Each reset emits a `goal_recovered`
        event and persists the DAG immediately.
        """
        recovered = self._dag.recover_active_goals()
        failed: list[str] = []
        for goal_id in list(recovered):
            goal = self._dag.get_goal(goal_id)
            if goal is None:
                continue
            self._append_status_event(
                goal_id,
                kind="goal_recovered",
                status=goal.status,
                detail={"attempts_after_crash": goal.attempts_after_crash},
            )
            if goal.attempts_after_crash > goal.max_retries:
                await self.fail_goal(
                    goal_id,
                    error=(
                        f"crash recovery budget exhausted "
                        f"({goal.attempts_after_crash}/{goal.max_retries})"
                    ),
                )
                failed.append(goal_id)
        await self._persist_status_now()
        return [gid for gid in recovered if gid not in failed]
