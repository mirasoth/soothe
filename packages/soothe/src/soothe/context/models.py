"""Data models for the Context Engine."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from soothe.context.dag_utils import expand_dependency_satisfaction_ids

logger = logging.getLogger(__name__)

# ── Status types ────────────────────────────────────────────────────────

GoalStatus = Literal[
    "pending",
    "active",
    "completed",
    "failed",
    "suspended",
    "blocked",
    "validated",
    "awaiting_clarification",
    "cancelled",
]

TERMINAL_STATES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})
BLOCKED_STATES: frozenset[str] = frozenset({"awaiting_clarification", "suspended"})

StepStatus = Literal[
    "pending",
    "active",
    "completed",
    "failed",
    "skipped",
    "decomposed",
    "superseded",
]

ExecutionHint = Literal["tool", "subagent", "remote", "auto"]
StepKind = Literal["action", "ask_user", "eval"]


MAX_GOAL_DEPTH = 5


# ── Evidence ledger ───────────────────────────────────────────────────────


class EvidenceEntry(BaseModel):
    """Evidence row for plan validation."""

    evidence_id: str
    summary: str = ""
    kind: Literal["tool", "bootstrap", "ledger"] = "bootstrap"


# ── Execution record ────────────────────────────────────────────────────


class StepExecution(BaseModel):
    """Record of CoreAgent execution for a step."""

    input_messages: list[dict[str, Any]] = Field(default_factory=list)
    output_messages: list[dict[str, Any]] = Field(default_factory=list)
    tokens_used: int = 0
    duration_ms: int = 0
    error: str | None = None
    error_type: str | None = None
    # IG-846: a clarification pause is progress, not a failure — a paused
    # segment snapshot sets `paused=True` with `error=None` so consumers
    # classify it structurally instead of sniffing error text.
    paused: bool = False
    pause_interrupt_id: str | None = None
    thread_id: str | None = None
    outcome: dict[str, Any] | None = None
    tool_call_count: int = 0
    subagent_task_completions: int = 0
    hit_subagent_cap: bool = False
    hit_tool_budget: bool = False
    hit_identical_repeat: bool = False
    retry_attempt: int = 1
    recovered_by_retry: bool = False
    prior_attempts_tool_calls: int = 0
    prior_attempts_duration_ms: int = 0


class DeferredItem(BaseModel):
    """Untrusted work item reported by an action thread at close."""

    description: str
    claimed_in_scope: bool = False


class StepCloseReport(BaseModel):
    """Structured action-thread close assessment."""

    # Required (no defaults): the structured-output post-validation relies on
    # `required` to reject hallucinated field names, and repair hints quote
    # the missing-field message back to the model.
    goal_portion_complete: bool
    early_exit: bool
    deferred_items: list[DeferredItem] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)
    # IG-845: producer-set marker, never produced by the model. True when the
    # structured close assessment could not run (fast model unavailable or the
    # structured call failed). The report is then neither completion nor
    # early-exit evidence — consumers mark it untrusted and require the Eval
    # to verify the step instead of fabricating an early exit.
    assessment_unavailable: bool = False

    @property
    def requires_eval(self) -> bool:
        """Whether this close report requires a coverage Eval."""
        return self.early_exit or bool(self.deferred_items)


# ── Coverage signals (RFC-SLP-005) ───────────────────────────

# Signal kinds that force a coverage Eval at ROOT_EVAL when unconsumed.
# `stalled` is excluded: it is a silence/heartbeat heuristic that long tool
# calls (vision, batch jobs) fire routinely — it is evidence for the decision
# model, never a hard trigger (IG-810 / IG-840).
AUDIT_REQUIRING_SIGNAL_KINDS = frozenset({"coverage_gap", "runaway_step", "scope_drift"})
# Confidence floor at which goal_likely_complete agrees with clean close
# reports for a zero-cost coverage-audit skip.
GOAL_LIKELY_COMPLETE_AUDIT_BAR = 0.8


class CoverageSignal(BaseModel):
    """Coverage/progress observation appended to a GoalNode.

    Written by the PCE monitor; consumed by ROOT_EVAL / finalize via
    consumed_by. Signal-only: signals never drive execution directly.
    """

    signal_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    goal_id: str
    source: Literal["pce", "eval_close"] = "pce"
    kind: Literal[
        "on_track",
        "coverage_gap",
        "goal_likely_complete",
        "runaway_step",
        "stalled",
        "scope_drift",
    ]
    confidence: float = 0.0
    evidence: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    consumed_by: Literal["root_eval", "finalize", "eval"] | None = None


class StepStatusEvent(BaseModel):
    """One fine-grained status transition on a CE goal or step.

    Append-only audit ring serialized with the goal so a restarted worker can
    see the last transitions even when no station-level save ran in between.
    """

    kind: str
    status: str
    step_id: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class DecomposeQuality(BaseModel):
    """Per-proposal decomposition outcome record.

    Computed at action-tree green from the StepDAG alone; signal-only —
    no decision consumes it in v1.
    """

    parent_step_id: str
    child_count: int = 0
    single_child: bool = False
    sequential_only: bool = False
    independent_children: int = 0
    deepest_chain_len: int = 0
    child_failures: int = 0
    child_retries: int = 0
    child_tool_calls_sum: int = 0
    child_duration_ms_sum: int = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


# ── Step DAG ────────────────────────────────────────────────────────────


class StepNode(BaseModel):
    """Single step within a goal's step DAG.

    Lineage / decompose fields: `parent_step_id`,
    `secondary_parent_step_ids`, `replacement_of`, `recompose_count`.
    Scheduler uses `dependencies` + `status` only.
    """

    id: str
    description: str
    status: StepStatus = "pending"
    dependencies: list[str] = Field(default_factory=list)
    plan_iteration: int = 0
    reasoning_trace: str | None = None
    execution: StepExecution | None = None
    prior_execution: StepExecution | None = None
    # IG-843: snapshots of segments that paused on a clarification interrupt.
    # Each pause appends the paused segment's execution so the resumed
    # segment's close assessment sees the accumulated work (loop 9ed4: a
    # 263-tool segment closed as "early exit with only an ask_user answer").
    pause_executions: list[StepExecution] = Field(default_factory=list)
    # IG-843: continuation backlink — the step ids whose close reports the
    # Eval derived this subtask from. Structured LLM declaration, not
    # content matching.
    derived_from_step_ids: list[str] = Field(default_factory=list)
    parent_step_id: str | None = None
    secondary_parent_step_ids: list[str] = Field(default_factory=list)
    replacement_of: str | None = None
    full_description: str | None = None
    expected_output: str | None = None
    coverage_evidence_fingerprint: str | None = None
    execution_hint: ExecutionHint | None = None
    recompose_count: int = 0
    kind: StepKind = "action"
    close_report: StepCloseReport | None = None
    task_complexity: str | None = None
    retry_count: int = 0


class StepDAG(BaseModel):
    """DAG of steps for a single goal."""

    nodes: dict[str, StepNode] = Field(default_factory=dict)

    def add_step(self, step: StepNode) -> None:
        """Add a step node to the DAG."""
        self.nodes[step.id] = step

    def ready_steps(self) -> set[str]:
        """Pending steps whose dependencies are all satisfied.

        Uses dependency token expansion to resolve composite step IDs
        and their local numeric aliases.
        """
        satisfied = expand_dependency_satisfaction_ids(self.completed_step_ids())
        ready: set[str] = set()
        for cid, node in self.nodes.items():
            if node.status != "pending":
                continue
            if all(dep in satisfied for dep in node.dependencies):
                ready.add(cid)
        return ready

    def completed_step_ids(self) -> set[str]:
        """Return IDs of all completed steps."""
        return {cid for cid, n in self.nodes.items() if n.status == "completed"}

    def decomposed_step_ids(self) -> set[str]:
        """Parents whose own work was delegated to committed children."""
        return {cid for cid, n in self.nodes.items() if n.status == "decomposed"}

    def failed_step_ids(self) -> set[str]:
        """Return IDs of all failed steps."""
        return {cid for cid, n in self.nodes.items() if n.status == "failed"}

    def pending_step_ids(self) -> set[str]:
        """Return IDs of all pending steps."""
        return {cid for cid, n in self.nodes.items() if n.status == "pending"}

    def mark_active(self, step_id: str) -> None:
        """Mark a pending step as actively executing (live UI / top)."""
        node = self.nodes.get(step_id)
        if node is not None and node.status == "pending":
            node.status = "active"

    def mark_completed(self, step_id: str, execution: StepExecution) -> None:
        """Mark a step completed and attach its execution record."""
        node = self.nodes.get(step_id)
        if node is not None:
            node.status = "completed"
            node.execution = execution

    def mark_failed(self, step_id: str, execution: StepExecution) -> None:
        """Mark a step failed and attach its execution record."""
        node = self.nodes.get(step_id)
        if node is not None:
            node.status = "failed"
            node.execution = execution

    def mark_skipped(self, step_id: str) -> None:
        """Mark a step as skipped."""
        node = self.nodes.get(step_id)
        if node is not None:
            node.status = "skipped"

    def mark_decomposed(self, step_id: str) -> None:
        """Mark a step as decomposed after its proposal was committed."""
        node = self.nodes.get(step_id)
        if node is not None:
            node.status = "decomposed"

    def mark_superseded(self, step_id: str) -> None:
        """Mark a step as superseded (B-lazy replace / obsolete step)."""
        node = self.nodes.get(step_id)
        if node is not None:
            node.status = "superseded"

    def reset_failed_step(self, step_id: str) -> bool:
        """Reset a failed step to pending for retry. Returns True if reset.

        Preserves the prior execution in `prior_execution` so the executor
        can inspect partial progress when re-dispatching.
        """
        node = self.nodes.get(step_id)
        if node is not None and node.status == "failed":
            node.prior_execution = node.execution
            node.status = "pending"
            node.execution = None
            return True
        return False

    def action_lineage_depth(self, step_id: str) -> int:
        """Depth along the parent chain, skipping `kind=eval` audit tiers.

        Root action step = 1; eval nodes never count, so
        coverage-continuation children keep the same decompose headroom as
        root children. Missing id → 0.
        """
        if step_id not in self.nodes:
            return 0
        depth = 0
        seen: set[str] = set()
        current: str | None = step_id
        while current is not None and current not in seen:
            seen.add(current)
            node = self.nodes.get(current)
            if node is None:
                break
            if node.kind != "eval":
                depth += 1
            current = node.parent_step_id
        return depth

    def tree_green(self) -> bool:
        """True when the StepDAG is coverage-ready for ROOT_EVAL.

        No pending/active steps; no unresolved failed leaves; every
        non-superseded leaf is completed; decomposed/superseded parents do not
        block.
        """
        if not self.nodes:
            return False
        for node in self.nodes.values():
            if node.status in ("pending", "active"):
                return False
            if node.status == "failed":
                return False
            if node.status == "skipped":
                # Skipped is terminal but not a successful leaf for coverage.
                continue
        # Every non-superseded, non-decomposed node must be completed (leaves)
        # or skipped. Decomposed parents are allowed.
        for node in self.nodes.values():
            if node.status in ("decomposed", "superseded", "skipped"):
                continue
            if node.status != "completed":
                return False
        return True

    def action_tree_green(self) -> bool:
        """True when action/ask-user work is terminal and has no failures."""
        action_nodes = [node for node in self.nodes.values() if node.kind != "eval"]
        if not action_nodes:
            return False
        for node in action_nodes:
            if node.status in ("pending", "active", "failed"):
                return False
            if node.status not in ("completed", "decomposed", "superseded", "skipped"):
                return False
        return True

    def latest_eval(self) -> StepNode | None:
        """Return the latest Eval by plan iteration, preserving insertion order."""
        eval_nodes = [node for node in self.nodes.values() if node.kind == "eval"]
        if not eval_nodes:
            return None
        return max(eval_nodes, key=lambda node: node.plan_iteration)

    def eval_required(self) -> bool:
        """Return whether a new Eval is required at action-tree green."""
        if not self.action_tree_green():
            return False
        latest = self.latest_eval()
        if latest is not None:
            return latest.status == "decomposed"
        action_nodes = [node for node in self.nodes.values() if node.kind == "action"]
        completed_leaves = [
            node
            for node in action_nodes
            if node.status == "completed"
            and not any(child.parent_step_id == node.id for child in action_nodes)
        ]
        used_decompose = any(node.status == "decomposed" for node in action_nodes)
        early_exit = any(
            node.close_report is not None and node.close_report.requires_eval
            for node in action_nodes
            if node.status == "completed"
        )
        return used_decompose or len(completed_leaves) > 1 or early_exit

    @property
    def chain_depth(self) -> int:
        """Longest dependency chain in the DAG (BFS, same as PlanDAG.max_chain_depth)."""
        if not self.nodes:
            return 0

        satisfied = expand_dependency_satisfaction_ids(self.completed_step_ids())

        dependents: dict[str, list[str]] = {cid: [] for cid in self.nodes}
        in_degree: dict[str, int] = {cid: 0 for cid in self.nodes}
        for cid, node in self.nodes.items():
            for dep in node.dependencies:
                if dep in satisfied:
                    continue
                if dep in dependents:
                    dependents[dep].append(cid)
                    in_degree[cid] += 1

        from collections import deque

        depth: dict[str, int] = {cid: 1 for cid in self.nodes}
        queue = deque(cid for cid, deg in in_degree.items() if deg == 0)
        max_depth = 1

        while queue:
            current = queue.popleft()
            current_depth = depth[current]
            max_depth = max(max_depth, current_depth)
            for dep in dependents[current]:
                depth[dep] = max(depth[dep], current_depth + 1)
                in_degree[dep] -= 1
                if in_degree[dep] == 0:
                    queue.append(dep)

        return max_depth

    @property
    def total_steps(self) -> int:
        """Total number of steps in the DAG."""
        return len(self.nodes)

    @property
    def completed_steps(self) -> int:
        """Count of completed steps."""
        return sum(1 for n in self.nodes.values() if n.status == "completed")

    @property
    def failed_steps(self) -> int:
        """Count of failed steps."""
        return sum(1 for n in self.nodes.values() if n.status == "failed")

    @property
    def success_rate(self) -> float:
        """Fraction of executed steps that completed successfully (0.0–1.0)."""
        executed = self.completed_steps + self.failed_steps
        if executed == 0:
            return 1.0
        return self.completed_steps / executed


# ── Goal DAG ────────────────────────────────────────────────────────────


class GoalNode(BaseModel):
    """Single goal in the unified Goal+Step DAG.

    Carries retry/send-back budgets, workspace, clarification state,
    accumulated guidance, and the completion report.
    """

    # Core identity
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:8])
    description: str
    priority: int = 50
    status: GoalStatus = "pending"

    # DAG relationships
    parent_id: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    informs: list[str] = Field(default_factory=list)
    conflicts_with: list[str] = Field(default_factory=list)

    # Embedded step DAG
    steps: StepDAG = Field(default_factory=StepDAG)

    # Lineage
    generating_reasoning: str | None = None
    source: Literal["user", "directive", "file_discovery", "decomposition", "reflection"] = "user"

    # Execution tracking (RFC-624 Phase 4 Step 4)
    iteration_count: int = 0  # Current iteration number for this goal
    total_tokens_used: int = 0
    total_duration_ms: int = 0
    max_iterations: int = 0
    thread_id: str | None = None
    assigned_loop_id: str | None = None
    previous_plan: dict[str, Any] | None = None
    action_history: list[str] = Field(default_factory=list)
    evidence_ledger: list[EvidenceEntry] = Field(
        default_factory=list,
        description="Append-only evidence ids (schema retained for persistence).",
    )

    # Bounded ring of fine-grained goal/step status transitions.
    status_events: list[StepStatusEvent] = Field(
        default_factory=list,
        description="Bounded ring of fine-grained status transitions.",
    )

    # RFC-SLP-005: bounded ring of PCE coverage signals.
    coverage_signals: list[CoverageSignal] = Field(
        default_factory=list,
        description="Bounded ring of coverage signals (PCE / eval close).",
    )

    # RFC-SLP-006: bounded ring of decomposition outcome records.
    decompose_quality: list[DecomposeQuality] = Field(
        default_factory=list,
        description="Bounded ring of per-proposal decompose quality records.",
    )

    # Retry/backoff (from Goal, RFC-204)
    retry_count: int = 0
    max_retries: int = 2
    send_back_count: int = 0  # Consensus send-backs
    max_send_backs: int = 3
    attempts_after_crash: int = 0  # RFC-222 H4

    # Workspace (from Goal, RFC-222). Submit contract lives in
    # jobs/{job_id}/GOAL.md (IG-702/IG-742), not a GoalNode path field.
    workspace: str | None = None  # Autopilot dispatch workspace

    # Completion/completion state (from Goal)
    # report is serialized GoalReport (avoid circular import)
    report: dict[str, Any] | None = None  # StrangeLoop ledger projection (IG-726)
    report_revision: int = 0  # Monotonic; Autopilot judge idempotency key
    judged_report_revision: int = 0  # Last report_revision already judged
    error: str | None = None  # Failure reason if status == "failed"
    pending_clarification: dict[str, Any] | None = None  # RFC-622

    # Guidance (from Goal, RFC-228)
    guidance_accumulated: list[dict[str, Any]] = Field(default_factory=list)

    # Operator verification criteria (RFC-228 job_create; host maturity in RFC-230)
    verification_rules: str | None = None

    # Job-level maturity snapshot (RFC-230) — set on rail job roots
    maturity: dict[str, Any] | None = None

    # LoopRail binding (P2) — job-scoped policy metadata on the DAG
    rail_id: str | None = None
    rail_tags: list[str] = Field(default_factory=list)
    branch_id: str | None = None
    branch_status: Literal["active", "pruned", "suspended"] | None = None
    role: str | None = None  # scout | planner | maker | checker | qa | root | …

    # Forced StrangeLoop intake scope for dispatch (IG-735).
    # null (default) → RailConfig.intake_scope, else loop intake classification.
    intake_scope: Literal["minimal", "simple", "complex"] | None = None

    # Cron job tracking (RFC-229)
    cron_job_id: str | None = None  # Cron job that spawned this goal (for recurring rescheduling)

    # Dreaming (NEW, RFC-625)
    topic: str | None = None  # Topic tag for cross-loop dreaming
    findings: list[str] = Field(default_factory=list)  # Key findings from execution
    distilled: bool = False  # Whether goal has been distilled

    # Timestamps
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # Set when entering suspended; cleared on reactivate (IG-713 notify timer)
    suspended_at: datetime | None = None
    # Set on every activation (reset on retry / send-back / crash recovery) so
    # execution elapsed counts only the current run, not queue wait.
    started_at: datetime | None = None

    # Plan-assess audit (; not replayed into assess prompts except Phase C inline)
    last_assessment: dict[str, Any] | None = None
    last_assessment_iteration: int | None = None
    last_gap_analysis: dict[str, Any] | None = None

    def touch(self) -> None:
        """Update updated_at timestamp."""
        self.updated_at = datetime.now(UTC)


class GoalStepDAGSnapshot(BaseModel):
    """Serializable snapshot of the full GoalStepDAG for persistence."""

    goals: list[GoalNode] = Field(default_factory=list)
    saved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class GoalStepDAG(BaseModel):
    """Top-level DAG of goals, each containing nested step DAGs."""

    goals: dict[str, GoalNode] = Field(default_factory=dict)

    # ── Goal lifecycle ──────────────────────────────────────────

    def add_goal(self, goal: GoalNode) -> None:
        """Add a goal to the DAG. Validates parent exists and depth limit."""
        if goal.parent_id:
            parent = self.goals.get(goal.parent_id)
            if parent is None:
                msg = f"Parent goal {goal.parent_id} not found."
                raise ValueError(msg)
            depth = self._goal_depth(goal.parent_id)
            if depth >= MAX_GOAL_DEPTH:
                msg = f"Goal depth limit ({MAX_GOAL_DEPTH}) exceeded. Parent {goal.parent_id} is at depth {depth}."
                raise ValueError(msg)
        self.goals[goal.id] = goal

    def get_goal(self, goal_id: str) -> GoalNode | None:
        """Return a goal by ID, or `None` if not found."""
        return self.goals.get(goal_id)

    def complete_goal(self, goal_id: str) -> None:
        """Mark a goal completed and release its loop assignment."""
        goal = self.goals.get(goal_id)
        if goal is not None:
            goal.status = "completed"
            goal.assigned_loop_id = None
            goal.updated_at = datetime.now(UTC)

    def fail_goal(self, goal_id: str, error: str) -> None:
        """Mark a goal failed and record the error message."""
        goal = self.goals.get(goal_id)
        if goal is not None:
            goal.status = "failed"
            goal.error = error
            goal.updated_at = datetime.now(UTC)

    def suspend_goal(self, goal_id: str, reason: str) -> None:
        """Mark a goal suspended and release its loop assignment."""
        goal = self.goals.get(goal_id)
        if goal is not None:
            goal.status = "suspended"
            goal.assigned_loop_id = None
            now = datetime.now(UTC)
            goal.updated_at = now
            if goal.suspended_at is None:
                goal.suspended_at = now
            _ = reason  # API parity / future audit

    def cancel_goal(self, goal_id: str) -> None:
        """Transition goal to cancelled (terminal state)."""
        goal = self.goals.get(goal_id)
        if goal is not None:
            goal.status = "cancelled"
            goal.updated_at = datetime.now(UTC)

    def collect_subtree_ids(self, root_id: str) -> list[str]:
        """Return `root_id` and all descendants, deepest-first.

        Used by cascading cancel so child workers are stopped before parents.
        Missing `root_id` yields an empty list.

        Args:
            root_id: Subtree root goal id.

        Returns:
            Goal ids in post-order (leaves before ancestors); `root_id` last.
        """
        if root_id not in self.goals:
            return []
        children: dict[str, list[str]] = {}
        for gid, goal in self.goals.items():
            if goal.parent_id:
                children.setdefault(goal.parent_id, []).append(gid)

        ordered: list[str] = []

        def _visit(gid: str) -> None:
            for child_id in children.get(gid, []):
                _visit(child_id)
            ordered.append(gid)

        _visit(root_id)
        return ordered

    def block_goal(self, goal_id: str) -> None:
        """Transition goal to blocked."""
        goal = self.goals.get(goal_id)
        if goal is not None:
            goal.status = "blocked"
            goal.updated_at = datetime.now(UTC)

    def unblock_goal(self, goal_id: str) -> None:
        """Transition goal from blocked back to pending."""
        goal = self.goals.get(goal_id)
        if goal is not None and goal.status == "blocked":
            goal.status = "pending"
            goal.updated_at = datetime.now(UTC)

    # ── Scheduling ──────────────────────────────────────────────

    def peek_ready_goals(self, limit: int = 1) -> list[GoalNode]:
        """Return ready candidates without mutation (read-only).

        Mirrors GoalEngine._filter_ready_candidates: filters by
        status == "pending", checks hard dependencies (all in
        TERMINAL_STATES), checks conflicts_with (no active goal).
        """
        active_ids = {gid for gid, g in self.goals.items() if g.status == "active"}
        ready: list[GoalNode] = []
        for goal in self.goals.values():
            if goal.status != "pending":
                continue
            # RFC-622: also skip goals in BLOCKED_STATES
            if goal.status in BLOCKED_STATES:
                continue
            deps_met = all(
                (dep := self.goals.get(dep_id)) is not None and dep.status in TERMINAL_STATES
                for dep_id in goal.depends_on
            )
            if not deps_met:
                continue
            has_conflict = any(dep_id in active_ids for dep_id in goal.conflicts_with)
            if has_conflict:
                continue
            ready.append(goal)
        ready.sort(key=lambda g: (-g.priority, g.created_at))
        return ready[:limit]

    def claim_goal(self, goal_id: str, loop_id: str | None = None) -> GoalNode | None:
        """Atomically transition goal to active.

        Re-checks conflicts and dependencies at claim time to prevent race conditions.
        Returns the goal if claimed, None if ineligible, conflict appeared, or deps unmet.
        """
        goal = self.goals.get(goal_id)
        if goal is None or goal.status != "pending":
            return None
        # Re-check conflicts at claim time
        active_ids = {
            gid for gid, g in self.goals.items() if g.status == "active" and gid != goal_id
        }
        if any(dep_id in active_ids for dep_id in goal.conflicts_with):
            logger.debug("Goal %s claim aborted: conflict appeared", goal_id)
            return None
        # Re-check dependencies at claim time
        deps_met = all(
            (dep := self.goals.get(dep_id)) is not None and dep.status in TERMINAL_STATES
            for dep_id in goal.depends_on
        )
        if not deps_met:
            logger.debug("Goal %s claim aborted: dependencies unmet", goal_id)
            return None
        now = datetime.now(UTC)
        goal.status = "active"
        goal.started_at = now
        goal.updated_at = now
        if loop_id:
            goal.assigned_loop_id = loop_id
        logger.debug("Claimed goal %s (loop_id=%s)", goal_id, loop_id)
        return goal

    def active_goals(self) -> list[GoalNode]:
        """Return all goals with `status=active`."""
        return [g for g in self.goals.values() if g.status == "active"]

    # ── Lineage ─────────────────────────────────────────────────

    def goal_lineage(self, goal_id: str) -> list[str]:
        """Return chain of goal descriptions from root to this goal."""
        chain: list[str] = []
        current_id: str | None = goal_id
        visited: set[str] = set()
        while current_id:
            if current_id in visited:
                break
            visited.add(current_id)
            goal = self.goals.get(current_id)
            if goal is None:
                break
            chain.append(goal.description)
            current_id = goal.parent_id
        chain.reverse()
        return chain

    # ── Snapshot ────────────────────────────────────────────────

    def snapshot(self) -> GoalStepDAGSnapshot:
        """Capture a serializable snapshot of all goals."""
        return GoalStepDAGSnapshot(goals=list(self.goals.values()))

    def restore_from_snapshot(self, snapshot: GoalStepDAGSnapshot) -> None:
        """Replace all goals from a previously captured snapshot."""
        self.goals.clear()
        for goal in snapshot.goals:
            self.goals[goal.id] = goal

    # ── Recovery ────────────────────────────────────────────────

    def recover_active_goals(self) -> list[str]:
        """Reset goals stuck in 'active' to 'pending' (crash recovery).

        Increments `attempts_after_crash` on each recovered goal (P1-3).
        """
        recovered: list[str] = []
        now = datetime.now(UTC)
        for goal in self.goals.values():
            if goal.status != "active":
                continue
            goal.assigned_loop_id = None
            goal.status = "pending"
            goal.attempts_after_crash += 1
            goal.updated_at = now
            recovered.append(goal.id)
            logger.warning(
                "Crash recovery: reset goal %s → pending (attempts_after_crash=%d)",
                goal.id,
                goal.attempts_after_crash,
            )
        return recovered

    # ── RFC-625: Monitor-required methods ──────────────────────────────

    def remove_goal(self, goal_id: str) -> bool:
        """Remove a goal from the DAG. Validates no dependents.

        Returns True if removed, False if goal not found or has dependents.
        """
        goal = self.goals.get(goal_id)
        if goal is None:
            return False

        # Check if any goal depends on this one
        dependents = self.get_goal_dependents(goal_id)
        if dependents:
            logger.warning(
                "Cannot remove goal %s: has dependents %s",
                goal_id,
                dependents,
            )
            return False

        del self.goals[goal_id]
        logger.info("Removed goal %s from DAG", goal_id)
        return True

    def merge_goals(
        self, goal_ids: list[str], merged_description: str, merged_id: str | None = None
    ) -> GoalNode | None:
        """Merge multiple goals into a single consolidated goal.

        Preserves union of dependencies, informs, and findings.
        Returns new merged goal, or None if any goal not found.
        """
        goals_to_merge = [self.goals.get(gid) for gid in goal_ids]
        if not all(goals_to_merge):
            logger.warning("Cannot merge: some goals not found")
            return None

        # Collect union of dependencies and informs
        merged_depends_on: set[str] = set()
        merged_informs: set[str] = set()
        merged_findings: list[str] = []
        merged_priority = max(g.priority for g in goals_to_merge)

        for g in goals_to_merge:
            merged_depends_on.update(g.depends_on)
            merged_informs.update(g.informs)
            merged_findings.extend(g.findings)
            # Remove self-references
            merged_depends_on.difference_update(goal_ids)
            merged_informs.difference_update(goal_ids)

        merged = GoalNode(
            id=merged_id or uuid.uuid4().hex[:8],
            description=merged_description,
            priority=merged_priority,
            status="pending",
            depends_on=list(merged_depends_on),
            informs=list(merged_informs),
            findings=merged_findings,
            source="decomposition",
            generating_reasoning=f"Merged from goals: {', '.join(goal_ids)}",
        )

        # Remove old goals (they have no dependents by construction)
        for gid in goal_ids:
            self.goals.pop(gid, None)

        self.goals[merged.id] = merged
        logger.info("Merged goals %s → %s", goal_ids, merged.id)
        return merged

    def is_dag_complete(self) -> bool:
        """Check if all goals in DAG are in terminal states."""
        if not self.goals:
            return True
        return all(g.status in TERMINAL_STATES for g in self.goals.values())

    def get_goals_by_status(self, status: GoalStatus | None = None) -> list[GoalNode]:
        """Filter goals by status (None = all goals)."""
        if status is None:
            return list(self.goals.values())
        return [g for g in self.goals.values() if g.status == status]

    def get_goal_dependents(self, goal_id: str) -> list[str]:
        """Get all goal IDs that depend on this goal."""
        dependents: list[str] = []
        for gid, g in self.goals.items():
            if goal_id in g.depends_on:
                dependents.append(gid)
        return dependents

    def update_dependencies(self, goal_id: str, depends_on: list[str]) -> bool:
        """Update goal dependencies (for mode switch flattening).

        Returns True if updated, False if goal not found.
        """
        goal = self.goals.get(goal_id)
        if goal is None:
            return False
        goal.depends_on = depends_on
        goal.touch()
        return True

    # ── Internal helpers ────────────────────────────────────────

    def _goal_depth(self, goal_id: str) -> int:
        depth = 0
        current_id: str | None = goal_id
        visited: set[str] = set()
        while current_id:
            if current_id in visited:
                break
            visited.add(current_id)
            goal = self.goals.get(current_id)
            if goal is None:
                break
            depth += 1
            current_id = goal.parent_id
            if depth > MAX_GOAL_DEPTH + 1:
                break
        return depth
