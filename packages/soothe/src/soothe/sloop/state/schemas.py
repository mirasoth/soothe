"""Schemas for StrangeLoop execution."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, PrivateAttr, model_validator
from soothe_nano.protocols.planner import planner_outcome_text_preview

from soothe.config.constants import DEFAULT_CLARIFICATION_HISTORY_CAP, DEFAULT_MAX_ITERATIONS
from soothe.goal_contracts import GoalEffect
from soothe.sloop.relay.ticket import ResumeTicket
from soothe.sloop.utils.messages import LoopAIMessage, LoopHumanMessage
from soothe.sloop.utils.subagent_catalog import (  # noqa: F401
    INTAKE_ONLY_WIRE_SUBAGENTS,
    filter_task_catalog_subagent_names,
    is_intake_only_wire_subagent,
    partition_subagent_specs,
    resolve_wire_subagent,
    spec_subagent_name,
)

logger = logging.getLogger(__name__)

ExecutionMode = Literal["parallel", "dependency"]
"""Planner/executor execution mode for step waves."""

_GOAL_PROGRESS_VALUES = frozenset({"none", "low", "medium", "high", "complete"})
GoalProgressLiteral = Literal["none", "low", "medium", "high", "complete"]


def _coerce_goal_progress(value: Any) -> str:
    """Map non-enum LLM prose to `none` so structured bind does not fail."""
    if isinstance(value, str) and value in _GOAL_PROGRESS_VALUES:
        return value
    return "none"


GoalProgress = Annotated[GoalProgressLiteral, BeforeValidator(_coerce_goal_progress)]
"""Descriptive progress level; invalid wire values coerce to `none`."""

# Property kwargs captured by LoopState's before-validator, consumed by
# `LoopState.__init__` right after Pydantic construction. ContextVar (not a
# class attribute) so failed constructions and concurrent threads cannot leak
# captured kwargs into unrelated instances.
_captured_property_kwargs: ContextVar[dict[str, Any]] = ContextVar(
    "loop_state_captured_property_kwargs", default={}
)


class EvidenceEntry(BaseModel):
    """Evidence row for plan validation."""

    evidence_id: str
    summary: str = ""
    kind: Literal["tool", "bootstrap", "ledger"] = "bootstrap"


StepKind = Literal["action", "ask_user", "eval"]
"""Step kind. `action` runs through CoreAgent; `ask_user` short-circuits
into the clarification relay."""


class PlanGenerateStep(BaseModel):
    """Single step in plan-generate structured output.

    Separate from `StepAction` so the LLM schema omits executor-only fields.
    Converted to `StepAction` when building `AgentDecision`. When
    `kind == "ask_user"`, the executor routes `questions` through the
    `ClarificationPolicy` instead of invoking CoreAgent.
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    description: str = Field(
        ...,
        description="Brief summary for TUI display (under 20 words).",
    )
    full_description: str | None = Field(
        default=None,
        description="Detailed execution prompt with key inputs (50-150 words).",
    )
    expected_output: str | None = Field(
        default=None,
        description="Concrete deliverable this step produces; omit when none exists.",
    )
    dependencies: list[str] | None = None
    continues_from: list[str] | None = Field(
        default=None,
        description="Completed composite step ids from prior plan waves.",
    )
    kind: StepKind = "action"
    questions: list[str] | None = None
    execution_hint: Literal["tool", "subagent", "remote", "auto"] = "auto"
    subagent: str | None = None

    @model_validator(mode="after")
    def _validate_ask_user(self) -> PlanGenerateStep:
        if self.kind == "ask_user" and not self.questions:
            msg = "ask_user step requires non-empty questions"
            raise ValueError(msg)
        return self


class StepAction(BaseModel):
    """Single step in execution strategy.

    Carries execution-critical fields used by the executor, including
    `full_description` for detailed context and `kind`/`questions` for
    `ask_user` steps routed through the clarification relay.
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    description: str = Field(
        ...,
        description="Brief summary for TUI display (under 20 words).",
    )
    full_description: str | None = Field(
        default=None,
        description="Detailed execution prompt with key inputs (50-150 words).",
    )
    expected_output: str | None = Field(
        default=None,
        description="Concrete deliverable this step produces; None when unspecified.",
    )
    dependencies: list[str] | None = None
    kind: StepKind = "action"
    questions: list[str] | None = None
    execution_hint: Literal["tool", "subagent", "remote", "auto"] = "auto"
    subagent: str | None = None
    requires_tool_use: bool | None = None
    is_dag_root: bool = Field(
        default=False,
        description="True when CE StepNode has no parent_step_id (root THREAD).",
    )
    task_complexity: str | None = Field(
        default=None,
        description="Per-step complexity (simple/complex); None falls back to goal-level intent.",
    )
    coverage_evidence_fingerprint: str | None = Field(
        default=None,
        description="Fingerprint of the boundary evidence an eval step audits.",
    )

    @model_validator(mode="after")
    def _validate_ask_user(self) -> StepAction:
        if self.kind == "ask_user" and not self.questions:
            msg = "ask_user step requires non-empty questions"
            raise ValueError(msg)
        return self


class AgentDecision(BaseModel):
    """LLM's decision on next action for goal execution.

    Hybrid model: can specify 1 step or N steps.

    Attributes:
        type: "execute_steps" or "final"
        steps: Steps to execute (can be 1 or N)
        execution_mode: `parallel` (default) or `dependency` when steps have dependencies
        reasoning: Why these steps advance toward goal
    """

    type: Literal["execute_steps", "final"]
    steps: list[StepAction]
    execution_mode: ExecutionMode = Field(
        default="parallel",
        description=(
            "Execute routing: 'parallel' (default) or 'dependency' when steps use dependencies. "
            "Never 'sequential'."
        ),
    )
    reasoning: str = ""

    @model_validator(mode="after")
    def validate_decision(self) -> AgentDecision:
        """Validate that execute_steps has at least one step."""
        if self.type == "execute_steps" and not self.steps:
            raise ValueError("execute_steps requires at least one step")
        return self

    def has_remaining_steps(self, completed_step_ids: set[str]) -> bool:
        """Check if there are steps not yet executed.

        Args:
            completed_step_ids: Set of completed step IDs

        Returns:
            True if there are remaining steps
        """
        from soothe.context.dag_utils import (
            expand_dependency_satisfaction_ids,
        )

        done = expand_dependency_satisfaction_ids(completed_step_ids)
        return any(s.id not in done for s in self.steps)

    def get_ready_steps(self, completed_step_ids: set[str]) -> list[StepAction]:
        """Get steps ready for execution (dependencies satisfied).

        Uses :func:`~soothe.context.dag_utils.expand_dependency_satisfaction_ids`
        so model-local dependency tokens (e.g. `01`) match prior-wave composite ids
        (e.g. `KFA-01`) when unambiguous, consistent with the unified plan DAG.

        Args:
            completed_step_ids: Set of completed step IDs

        Returns:
            List of steps ready to execute
        """
        from soothe.context.dag_utils import (
            expand_dependency_satisfaction_ids,
        )

        done = expand_dependency_satisfaction_ids(completed_step_ids)
        ready = []
        for step in self.steps:
            if step.id in done:
                continue
            if step.dependencies and any(d not in done for d in step.dependencies):
                continue
            ready.append(step)
        return ready


PLAN_ID_LENGTH = 3
PLAN_ID_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _plan_id_prefix_from_step_id(step_id: str) -> str | None:
    """Return the first plan-scope segment when `step_id` is `PLAN-suffix`."""
    if "-" not in step_id:
        return None
    prefix, _ = step_id.split("-", 1)
    if len(prefix) == PLAN_ID_LENGTH and prefix.isalpha() and prefix.isupper():
        return prefix
    return None


def composite_step_id(raw_id: str, plan_id: str) -> str:
    """Build scoped step id `PLAN-MODEL`; idempotent if `raw_id` already has this plan prefix."""
    prefix = f"{plan_id}-"
    if raw_id.startswith(prefix):
        return raw_id
    return f"{prefix}{raw_id}"


def allocate_plan_id() -> str:
    """Return a random 3-character plan scope id (uppercase `A-Z` only).

    Plan ids distinguish step waves within a single loop; they are not required
    to be unique across loops or threads. Step uniqueness within a loop comes
    from `composite_step_id` scoping.

    Returns:
        Three uppercase letters from :data:`PLAN_ID_ALPHABET`.
    """
    return "".join(secrets.choice(PLAN_ID_ALPHABET) for _ in range(PLAN_ID_LENGTH))


_STEP_ID_TRAILING_DIGITS = re.compile(r"(\d+)$")


def trailing_numeric_suffix_from_step_id(step_id: str) -> int | None:
    """Parse a positive integer suffix used for goal-continuous step numbering.

    Prefer the segment after the last hyphen (`KFA-07` → 7). If there is no hyphen,
    use the last run of digits (`step_004` → 4). Returns None when no digits found.

    Args:
        step_id: Step identifier (may include scope prefix).

    Returns:
        Parsed non-negative integer, or None when not applicable.
    """
    s = step_id.strip()
    if not s:
        return None
    if "-" in s:
        tail = s.rsplit("-", 1)[-1]
        if tail.isdigit():
            return int(tail, 10)
    m = _STEP_ID_TRAILING_DIGITS.search(s)
    if m:
        return int(m.group(1), 10)
    return None


class FollowOn(BaseModel):
    """Goal handoff signal carried on the ``completed`` event.

    Unified contract for every interaction mode that ends a goal with work
    still pending (plan-mode approve and execute-origin ask verdicts today).
    The daemon consumes ``follow_on`` through one enqueue branch
    regardless of the producing mode.

    - ``confirmation="auto"``: the daemon enqueues immediately after the
      producing goal's stream ends (plan approve — the review card already
      confirmed the user's intent).
    - ``confirmation="user"``: the daemon parks the handoff as a pending
      goal handoff; execution starts only on an explicit client confirm.
    """

    follow_on_id: str = Field(
        description=(
            "Unique handoff id (``fol_<hex>``). Stamped on the enqueued goal "
            "input as ``_follow_on_id`` so the daemon can enforce "
            "consume-once idempotency across replays and re-entrant enqueues."
        ),
    )
    kind: Literal["exec"] = Field(
        default="exec",
        description="Handoff kind. ``exec`` continues into a mutating execution goal.",
    )
    goal_prompt: str = Field(
        description="Runner-built continuation prompt for the follow-on goal.",
    )
    plan_path: str | None = Field(
        default=None,
        description=(
            "Approved plan artifact path for DISPATCH grounding. Set by the "
            "plan-mode producer only; None otherwise."
        ),
    )
    origin_mode: Literal["agent", "plan", "ask"] = Field(
        default="agent",
        description=(
            "Interaction mode of the producing goal. The client follow-up bar "
            "seeds its highlighted default from it: agent-origin hands off to "
            "agent execution, ask-origin to the plan-first ladder."
        ),
    )
    confirmation: Literal["auto", "user"] = Field(
        default="auto",
        description=(
            "``auto`` enqueues without further user action; ``user`` parks "
            "the handoff until the client confirms it."
        ),
    )


def mint_follow_on(
    goal_prompt: str,
    *,
    origin_mode: str,
    plan_path: str | None = None,
    confirmation: str = "user",
) -> FollowOn:
    """Mint a user-confirmed (or auto) exec follow-on handoff.

    Single owner of the minting ritual — the `fol_<hex>` id format the
    daemon stamps as `_follow_on_id` for consume-once idempotency, the
    `exec` kind, and the mode/confirmation defaults. Previously spelled
    field-by-field at three producer sites; a drifting id format would break
    the daemon's idempotency stamping.
    """
    return FollowOn(
        follow_on_id=f"fol_{uuid.uuid4().hex[:12]}",
        kind="exec",
        goal_prompt=goal_prompt,
        plan_path=plan_path,
        origin_mode=origin_mode,
        confirmation=confirmation,
    )


class PlanResult(BaseModel):
    """Plan phase output with full reasoning chain.

    Combines planning, progress assessment, and goal-distance estimation
    in a single structured response.
    """

    status: Literal["continue", "replan", "done"]
    evidence_summary: str = ""
    goal_progress: GoalProgress = "none"
    """Descriptive progress level inherited from assessment."""

    assessment_reasoning: str = Field(default="", max_length=500)
    """Reserved; assess-phase schema has no separate justification string."""

    next_action: str = Field(default="", max_length=500)
    """Internal next-step hint for loop orchestration (not forwarded to TUI)."""

    plan_action: Literal["keep", "new"] = "new"
    decision: AgentDecision | None = None
    full_output: str | None = None

    effects: list[GoalEffect] = Field(
        default_factory=list,
        max_length=50,
        description="Domain-agnostic side-effect claims when status is done",
    )

    wave_plan: dict[str, Any] | None = Field(
        default=None,
        description="Optional inline flat WavePlan for architecture fan-out ingest",
    )
    wave_plan_path: str | None = Field(
        default=None,
        max_length=1024,
        description="Optional path to flat WavePlan JSON for host ingest",
    )

    require_goal_completion: bool = Field(default=False)
    """Dynamic goal completion decision (optimization to skip extra LLM call when not needed)."""

    terminal_after_execute: bool = Field(default=False)
    """When True, the plan asserts its single step IS the goal completion.

    The Loop Graph routes from `record_progress` directly toward finalize /
    goal completion when this flag is set (e.g. wired-subagent one-step plans).
    Default False elsewhere.
    """

    follow_on: FollowOn | None = Field(
        default=None,
        description=(
            "Goal handoff signal (unified follow-on contract): enqueue a "
            "follow-on goal when this goal terminates. Set by the plan-mode "
            "approve producer today (kind=exec, confirmation=auto, carrying "
            "the approved plan path); None otherwise. Rides the `completed` "
            "event to the runner/daemon, which owns the single enqueue path "
            "and guard line for every producing mode."
        ),
    )

    @model_validator(mode="after")
    def _validate_plan_action(self) -> PlanResult:
        """Ensure keep/new and decision align when status requires execution.

        plan_action='keep' CAN have decision (optional, not enforced).
        Only enforce that plan_action='new' requires decision when not done.
        """
        if self.status != "done" and self.plan_action == "new" and self.decision is None:
            raise ValueError("plan_action 'new' requires decision when status is not done")
        return self

    def should_continue(self) -> bool:
        """Check if loop should continue with current strategy."""
        return self.status == "continue"

    def should_replan(self) -> bool:
        """Check if loop should replace the current plan."""
        return self.status == "replan"

    def is_done(self) -> bool:
        """Check if goal is achieved."""
        return self.status == "done"


class ToolCallHead(BaseModel):
    """One tool invocation captured from the most recent execute wave.

    Attributes:
        name: Tool name (e.g. `run_command`, `read_file`).
        head: First non-empty line of the tool message content, stripped and
            truncated at 120 chars. Empty string preserves the tool-name
            signal when the output is empty or unparseable.
    """

    name: str = Field(max_length=64)
    head: str = Field(default="", max_length=120)


class WaveStepProgress(BaseModel):
    """One executed step row in the most recent wave."""

    step_id: str = Field(default="", max_length=64)
    description: str = Field(default="", max_length=500)
    status: Literal["completed", "failed", "unknown"] = "unknown"
    outcome_preview: str = Field(default="", max_length=200)


class PriorProgressDigest(BaseModel):
    """Compact snapshot of the most recent execute wave.

    Refreshed by the executor at the end of every wave. Used for interrupt
    digests and execute-side progress context.
    """

    iteration: int
    wave_index: int = 0
    steps_completed: int = 0
    steps_failed: int = 0
    tool_calls: list[ToolCallHead] = Field(default_factory=list, max_length=8)
    evidence_excerpts: list[str] = Field(default_factory=list, max_length=3)
    step_summaries: list[WaveStepProgress] = Field(default_factory=list, max_length=8)
    derived_progress_hint: Literal["none", "low", "medium", "high"] = "low"


class PlanGeneration(BaseModel):
    """Runtime plan-generate result.

    Built server-side from `PlanGenerationWire` LLM output. Not sent
    directly as the structured-output schema to plan-generate models.

    Attributes:
        type: Decision type for the plan.
        steps: Steps for the plan. Required non-empty when `type='execute_steps'`.
            May be empty when `type='final'` (same as `AgentDecision`).
        execution_mode: Execution mode for `steps`. When `type` is set but the model
            omits this field, it defaults to `parallel`.
    """

    type: Literal["execute_steps", "final"] | None = None
    steps: list[PlanGenerateStep] = Field(default_factory=list)
    execution_mode: ExecutionMode | None = Field(
        default=None,
        description=(
            "Only 'parallel' (default when omitted) or 'dependency' if steps declare dependencies. "
            "Never 'sequential'."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _default_execution_mode(cls, data: Any) -> Any:
        """Default execution_mode when typed plan dict omits it."""
        if not isinstance(data, dict):
            return data
        if data.get("type") is None:
            return data
        if data.get("execution_mode") is None:
            return {**data, "execution_mode": "parallel"}
        return data

    @model_validator(mode="after")
    def _validate_generation_fields(self) -> PlanGeneration:
        """Ensure typed plan-generate output includes required step fields."""
        if self.type is None:
            raise ValueError("plan generation requires type")
        if self.type == "execute_steps" and not self.steps:
            raise ValueError("type 'execute_steps' requires non-empty steps")
        return self


class StepExecutionRecord(BaseModel):
    """Result from executing a single step.

    Attributes:
        step_id: ID of the step
        success: Whether execution succeeded
        outcome: Structured metadata from tool execution
        error: Error message (if failed)
        error_type: Error classification
        duration_ms: Execution duration in milliseconds
        thread_id: Thread used for execution
        tool_call_count: Main-graph tool calls during execution (excludes subgraph).
        subgraph_tool_call_count: Namespaced subagent tool calls during execution.
        subagent_task_completions: Completed `task` tool results at graph root.
        hit_subagent_cap: True when streaming stopped early due to subagent task cap.
        hit_tool_budget: True when streaming stopped early due to per-step tool call cap.
        hit_identical_repeat: True when recent tool calls formed a repeating
            cycle, tripping the degenerate-repetition circuit breaker.
        retry_attempt: 1-based attempt index of the finalized execution (1 = first
            attempt, no retry happened).
        recovered_by_retry: True when a prior attempt failed and a later attempt
            succeeded.
        prior_attempts_tool_calls: Summed tool calls across the failed attempts that
            preceded this record.
        prior_attempts_duration_ms: Summed duration across those failed attempts.
        context_occupancy_tokens: Tokens occupying this step's own context window at
            completion (last hop's prompt + completion, or an estimate).
        context_percentage_consumed: Fraction (0..1) of the context window occupied
            by this step's own context; 0 when not measured.
    """

    step_id: str
    success: bool
    outcome: dict = Field(default_factory=dict)  # RFC-211
    error: str | None = None
    error_type: Literal["execution", "tool", "timeout", "policy", "unknown", "fatal"] | None = None
    duration_ms: int
    thread_id: str
    tool_call_count: int = 0
    subgraph_tool_call_count: int = 0
    subagent_task_completions: int = 0
    hit_subagent_cap: bool = False
    hit_tool_budget: bool = False
    hit_identical_repeat: bool = False
    had_recoverable_tool_errors: bool = False
    retry_attempt: int = 1
    recovered_by_retry: bool = False
    prior_attempts_tool_calls: int = 0
    prior_attempts_duration_ms: int = 0
    context_occupancy_tokens: int = 0
    context_percentage_consumed: float = 0.0

    def to_evidence_string(self, *, truncate: bool = True) -> str:
        """Convert to evidence string for judgment.

        Uses outcome metadata to generate concise, informative summaries.

        Args:
            truncate: If True, generate concise summary.
                     If False, return detailed summary for final response.

        Returns:
            Human-readable evidence string
        """
        if not self.success:
            return f"Step {self.step_id}: ✗ Error: {self.error}"

        # Use outcome metadata (RFC-211)
        return self._outcome_to_evidence_string(truncate)

    def _outcome_to_evidence_string(self, truncate: bool) -> str:
        """Generate evidence from outcome metadata.

        Args:
            truncate: Whether to generate concise summary

        Returns:
            Human-readable evidence string based on outcome type
        """
        outcome_type = self.outcome.get("type", "unknown")
        tool_name = self.outcome.get("tool_name", "tool")
        success_indicators = self.outcome.get("success_indicators", {})
        entities = self.outcome.get("entities", [])

        # Tool-specific summaries
        if outcome_type == "file_read":
            lines = success_indicators.get("lines", 0)
            files_found = success_indicators.get("files_found", 0)
            entity_preview = ", ".join(entities[:3]) if entities else "files"

            if truncate:
                return f"Step {self.step_id}: ✓ {tool_name} ({lines} lines, {files_found} files) - {entity_preview}"
            else:
                return f"Step {self.step_id}: ✓ Read {lines} lines from {files_found} files: {entity_preview}"

        elif outcome_type == "file_write":
            files_written = success_indicators.get("files_written", 0)
            entity_preview = ", ".join(entities[:3]) if entities else "files"

            return f"Step {self.step_id}: ✓ {tool_name} ({files_written} files) - {entity_preview}"

        elif outcome_type == "web_search":
            results_count = success_indicators.get("results_count", 0)
            domains = entities[:3] if entities else []

            if truncate:
                return f"Step {self.step_id}: ✓ {tool_name} ({results_count} results)"
            else:
                domain_str = ", ".join(domains) if domains else "various sources"
                return f"Step {self.step_id}: ✓ Found {results_count} results from: {domain_str}"

        elif outcome_type == "code_exec":
            exit_code = success_indicators.get("exit_code", 0)
            stdout_lines = success_indicators.get("stdout_lines", 0)

            status = "success" if exit_code == 0 else f"exit code {exit_code}"
            return f"Step {self.step_id}: ✓ {tool_name} ({status}, {stdout_lines} lines)"

        elif outcome_type == "subagent":
            preview_src = planner_outcome_text_preview(self.outcome)
            tool_name = self.outcome.get("tool_name", "task")
            if preview_src:
                if truncate:
                    prev = preview_src[:800] + ("…" if len(preview_src) > 800 else "")
                else:
                    prev = preview_src
                return f"Step {self.step_id}: ✓ {tool_name} — {prev}"
            completed = success_indicators.get("completed", False)
            artifacts = success_indicators.get("artifacts_created", 0)
            entity_preview = ", ".join(entities[:3]) if entities else "artifacts"

            status = "completed" if completed else "in progress"
            return f"Step {self.step_id}: ✓ Subagent {status} ({artifacts} artifacts) - {entity_preview}"

        else:
            # Generic fallback
            size = self.outcome.get("size_bytes", 0)
            return f"Step {self.step_id}: ✓ {tool_name} (size: {size} bytes)"


# Memory bounds for unbounded lists
MAX_STEP_RESULTS_PER_GOAL = 50  # Cap historical step results
MAX_LOOP_MESSAGES_PER_GOAL = 200  # Cap message ledger
MAX_ACTION_HISTORY_PER_GOAL = 20  # Cap action descriptions
MAX_EVIDENCE_LEDGER_PER_GOAL = 100  # Cap evidence entries

# RFC-624 Phase 4: StepExecutionRecord mapping helpers
_VALID_ERROR_TYPES = {"execution", "tool", "timeout", "policy", "unknown", "fatal"}


def _clamp_error_type(raw: str | None) -> str | None:
    """Clamp error_type to StepExecutionRecord's Literal union; unknown values → 'unknown'."""
    if raw is None:
        return None
    return raw if raw in _VALID_ERROR_TYPES else "unknown"


def _step_node_to_result(node: Any) -> StepExecutionRecord:
    """Map CE StepNode + StepExecution to LoopState StepExecutionRecord."""
    ex = node.execution
    return StepExecutionRecord(
        step_id=node.id,
        success=node.status == "completed",
        outcome=ex.outcome or {},
        error=ex.error,
        error_type=_clamp_error_type(ex.error_type),
        duration_ms=ex.duration_ms,
        thread_id=ex.thread_id or "",
        tool_call_count=ex.tool_call_count,
        subagent_task_completions=ex.subagent_task_completions,
        hit_subagent_cap=ex.hit_subagent_cap,
        hit_tool_budget=ex.hit_tool_budget,
        hit_identical_repeat=getattr(ex, "hit_identical_repeat", False),
    )


class LoopState(BaseModel):
    """State for the agentic loop.

    Bounded lists prevent memory leaks from unbounded accumulation during
    long-running queries with many iterations. Several fields are CE-backed
    properties when bound to a ContextEngine.
    """

    goal: str
    goal_user_submission: str | None = Field(
        default=None,
        description="User-submitted line before /skill: expansion (Langfuse / UX).",
    )
    skill_context: str | None = Field(
        default=None,
        description="Skill reference text for execute-step SKILL_CONTEXT when goal expanded from /skill:.",
    )
    # one-shot approved intake-planner artifact for DISPATCH root grounding (RFC-904).
    approved_plan_path: str | None = Field(
        default=None,
        description=(
            "Workspace path of an operator-approved intake plan artifact "
            "(cleared after DISPATCH grounds the root)."
        ),
    )
    approved_plan_markdown: str | None = Field(
        default=None,
        description=(
            "Frontmatter-stripped approved plan body for DISPATCH root grounding "
            "(cleared after first consume)."
        ),
    )
    thread_id: str
    workspace: str | None = None  # Thread-specific workspace (RFC-103)
    iteration: int = 0
    max_iterations: int = DEFAULT_MAX_ITERATIONS

    current_decision: AgentDecision | None = None
    plan_id: str | None = None
    previous_plan: PlanResult | None = None
    evidence_summary: str = ""
    working_memory: Any | None = None

    # CE-backed property caches (RFC-624 Phase 4). When CE is not bound,
    # these caches serve as the authoritative store. When CE is bound,
    # the @property accessors query CE and these caches are unused.
    _loop_messages_cache: list[LoopHumanMessage | LoopAIMessage] = PrivateAttr(default_factory=list)
    _step_results_cache: list[StepExecutionRecord] = PrivateAttr(default_factory=list)
    _completed_step_ids_cache: set[str] = PrivateAttr(default_factory=set)

    evidence_ledger: list[EvidenceEntry] = Field(
        default_factory=list,
        description="Append-only evidence ids for plan validation.",
    )

    # RFC-624 Phase 4: CE binding. When set, @property accessors query CE
    # for loop_messages, step_results, and completed_step_ids.
    _ce: Any | None = PrivateAttr(default=None)
    _ce_goal_id: str | None = PrivateAttr(default=None)
    # Memoization for CE-backed loop_messages rebuild (RFC-214 performance):
    # caches the rebuilt list keyed on the ledger's revision counter so
    # repeated accesses between mutations return O(1) instead of O(n).
    _loop_msg_cache_revision: int | None = PrivateAttr(default=None)
    _loop_msg_cache_result: list[LoopHumanMessage | LoopAIMessage] = PrivateAttr(
        default_factory=list
    )

    @model_validator(mode="before")
    @classmethod
    def _capture_property_kwargs(cls, data: Any) -> Any:
        """Route loop_messages/step_results/completed_step_ids kwargs to caches.

        These fields are @property accessors (not Pydantic fields), but callers
        may still pass them as constructor kwargs. This validator extracts them
        so they can be assigned after Pydantic construction.
        """
        if isinstance(data, dict):
            data = dict(data)  # avoid mutating the original
            captured = {
                k: data.pop(k)
                for k in ("loop_messages", "step_results", "completed_step_ids")
                if k in data
            }
            # Stash in a ContextVar (not on the class): a class-level store
            # leaks captured kwargs from a FAILED construction into the next
            # valid instance built in the same context, and is shared across
            # concurrently constructing threads. A ContextVar is scoped per
            # thread/task and always reset here — validation runs exactly once
            # per construction, immediately before `__init__` consumes it.
            _captured_property_kwargs.set(captured)
        return data

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the loop state and apply captured property kwargs to caches."""
        super().__init__(**kwargs)
        # Apply any captured property kwargs to the private caches. The
        # `finally` reset keeps a failed `super().__init__` (validation error)
        # from bleeding the captured kwargs into the next construction.
        try:
            pending = _captured_property_kwargs.get()
            if pending:
                if "loop_messages" in pending:
                    self._loop_messages_cache = pending["loop_messages"]
                if "step_results" in pending:
                    self._step_results_cache = pending["step_results"]
                if "completed_step_ids" in pending:
                    self._completed_step_ids_cache = pending["completed_step_ids"]
        finally:
            _captured_property_kwargs.set({})

    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    total_duration_ms: int = 0

    # Last Act wave metrics for Plan prompts
    last_wave_tool_call_count: int = 0
    last_wave_subagent_task_count: int = 0
    last_wave_hit_subagent_cap: bool = False
    last_wave_hit_tool_budget: bool = False
    last_wave_hit_identical_repeat: bool = False
    last_wave_output_length: int = 0
    last_wave_error_count: int = 0
    total_tokens_used: int = 0
    # True when any wave contributed content-based estimates instead of real
    # provider usage (absent usage_metadata). Consumers render such totals as
    # approximate (e.g. "N+ tokens") instead of exact counts.
    token_usage_estimated: bool = False

    # Action history for progressive specificity tracking (RFC-603)
    action_history: list[str] = Field(
        default_factory=list,
        description="Chronological action descriptions for progression tracking",
    )

    # Last Execute wave provenance for auto final response
    last_wave_answer_from_delegate_final: bool = False
    last_execute_wave_parallel_multi_step: bool = False
    continue_loop: bool = False  # RFC-225: True when loop has prior goals

    # RFC-227: per-wave digest produced by the executor.
    prior_progress: PriorProgressDigest | None = Field(
        default=None,
        description="Most-recent execute wave snapshot for plan-phase grounding.",
    )

    # RFC-105: Progressive skill loading durability snapshot
    sent_skill_names: set[str] = Field(default_factory=set)
    activated_skill_names: set[str] = Field(default_factory=set)
    invoked_skill_names: set[str] = Field(default_factory=set)
    invoked_skill_bodies: dict[str, str] = Field(default_factory=dict)

    # Progressive builtin-tool loading durability snapshot
    sent_tool_names: set[str] = Field(default_factory=set)
    promoted_tool_names: set[str] = Field(default_factory=set)

    # RFC-412: MCP progressive disclosure durability snapshot
    mcp_activation_sent: set[str] = Field(default_factory=set)
    mcp_activation_promoted: set[str] = Field(default_factory=set)
    disabled_mcp_servers: set[str] = Field(default_factory=set)
    cached_mcp_resources: dict[str, str] = Field(default_factory=dict)

    # Slash invocation signal — consumed once by executor then cleared
    slash_invoked_skill_name: str | None = Field(
        default=None,
        description="Skill name from /skill: expansion; seeded into skill_activation by executor.",
    )
    slash_invoked_skill_body: str | None = Field(
        default=None,
        description="Skill body from /skill: expansion; seeded into skill_activation by executor.",
    )
    routing_classification: Any | None = Field(
        default=None,
        description="RoutingClassification for Plan + Execute.",
    )

    # Runtime cache for step thread isolation (message injection, no checkpoint fork).
    # NOT a source of truth: the Context Engine is the registry for step→thread
    # mapping (StepExecution.thread_id, goal_records.thread_id, ledger execute_step
    # rows). This dict only serves in-loop thread reuse and may be empty on resume.
    step_thread_ids: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Runtime cache of step_id → thread_id for thread reuse. "
            "Not a registry — the Context Engine owns step→thread mapping."
        ),
    )
    # Interrupt-resume identity (thread + step) for an ask_user /
    # action_requests interrupt. Set by the executor when capturing
    # GraphInterrupt; read by the resume path to re-enter the CoreAgent on the
    # same thread (Command(resume=...)) and re-emit step_started with the
    # original step identity, keeping the TUI step card stable across the
    # interrupt. Carried on a single channel (consolidates the former three
    # separate scalar fields).
    resume_ticket: ResumeTicket | None = Field(
        default=None,
        description="Interrupt-resume identity (thread_id + step_id + step_description).",
    )
    # Circuit-breaker counters that persist across graph re-entries within a
    # single goal run. Each key is a step_id; the value is the number of
    # times that step has been dispatched by the Executor. Prevents infinite
    # re-dispatch when a model failure (e.g. blocked API key) causes the DAG
    # to re-dispatch the same step repeatedly with no real progress.
    step_dispatch_counts: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Per-step consecutive unproductive dispatch count for circuit-breaker "
            "detection. Reset by a successful dispatch or a pause that made tool "
            "progress. Persists across graph re-entries within a goal run."
        ),
    )
    # Per-step tool calls already spent across dispatches. Makes the per-step
    # tool budget cumulative over a goal run instead of re-granted per dispatch.
    step_tool_calls_spent: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Per-step tool calls consumed across all dispatches in a goal run, "
            "for cumulative tool-budget enforcement."
        ),
    )
    # Consecutive empty-completion counter per step_id. An "empty completion"
    # is a step that finished with main_tools=0 and output below the
    # meaningful threshold. After N consecutive empties, the step is
    # force-failed by the executor's watchdog.
    step_consecutive_empty: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Per-step consecutive empty-completion count for watchdog "
            "detection. Persists across graph re-entries within a goal run."
        ),
    )
    # Per-step failure-mode signature of the last dispatch. When the same
    # mode repeats, the breaker treats it as a deterministic stall and
    # attempts a guided retry before tripping fatally.
    step_failure_modes: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Per-step failure-mode signature of the last dispatch, for "
            "deterministic-stall detection. Persists across graph re-entries."
        ),
    )
    # Per-step latest `write_todos` payload (list of todo dicts). Lets an
    # interrupted goal's digest surface the in-flight work plan even when no
    # step has closed yet (mid-first-wave cancel has no step rows).
    step_todo_snapshots: dict[str, list[dict[str, Any]]] = Field(
        default_factory=dict,
        description=(
            "Per-step latest write_todos payload. Consumed by the "
            "goal_interrupted digest as in-flight execute evidence."
        ),
    )
    # Per-step final finish-vs-split verdict from the decompose JEV state.
    # A retry attempt seeds its fresh JevStepState from here so the t=0
    # classifier does not re-run on an identical tool trajectory.
    step_jev_verdicts: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Per-step final decompose finish-vs-split verdict. Seeds the "
            "retry attempt's JEV state via bind_decompose_runtime."
        ),
    )
    # Per-step flag: True once a guided retry was injected for this step.
    step_guided_retry_done: dict[str, bool] = Field(
        default_factory=dict,
        description=(
            "Per-step flag: True once a guided retry was injected. "
            "Persists across graph re-entries within a goal run."
        ),
    )
    # Per-step pending guided-retry message. The breaker writes here and
    # resets the dispatch count; the executor consumes it at step entry.
    step_guided_retry_messages: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Per-step pending guided-retry message. The executor "
            "consumes and clears this on the next dispatch."
        ),
    )

    # Cross-turn clarification memory (RFC-622 enhancement). Append-only log of
    # resolved clarifications within this goal run, so veritas can reference
    # prior Q&A when answering subsequent clarifications for the same goal.
    clarification_history: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=DEFAULT_CLARIFICATION_HISTORY_CAP,
        description=(
            "Append-only log of resolved clarifications. Each entry: "
            "{questions, answers, source, confidence}. Capped at "
            f"{DEFAULT_CLARIFICATION_HISTORY_CAP} entries."
        ),
    )

    def bind_ce(self, ce: Any, goal_id: str) -> None:
        """Bind this LoopState to a ContextEngine instance.

        After binding, @property accessors for loop_messages, step_results,
        and completed_step_ids query CE instead of the local cache.

        Args:
            ce: ContextEngine instance.
            goal_id: Active goal ID in the CE DAG.
        """
        self._ce = ce
        self._ce_goal_id = goal_id
        # Clear caches — CE is now authoritative
        self._loop_messages_cache.clear()
        self._step_results_cache.clear()
        self._completed_step_ids_cache.clear()
        # Invalidate CE-backed memoization
        self._loop_msg_cache_revision = None
        self._loop_msg_cache_result.clear()

    def token_usage_source(self) -> str:
        """Provenance for ``total_tokens_used``: "actual" or "estimated".

        "estimated" means at least one wave contributed content-based
        estimates instead of real provider usage; totals that mix both are
        still approximate, so the flag is sticky once set.
        """
        return "estimated" if self.token_usage_estimated else "actual"

    @property
    def loop_messages(self) -> list[LoopHumanMessage | LoopAIMessage]:
        """Ordered adjacent Human-AI message pairs for all orchestration turns.

        When CE is bound, queries the CE ledger (fresh data each call).
        When CE is not bound, returns the local cache.

        For callers in async contexts, prefer `await state.get_loop_messages()`
        which runs the CE rebuild off the event loop via `asyncio.to_thread`.
        This sync property returns the memoized cache when valid, or falls back
        to a synchronous rebuild for callers that cannot await.
        """
        if self._ce is None:
            return self._loop_messages_cache
        # Memoize the CE rebuild keyed on the ledger's revision counter:
        # repeated accesses between mutations return the cached list (O(1))
        # instead of rebuilding the full list from the ledger (O(n)).
        try:
            current_revision = self._ce.ledger.revision
        except Exception:
            current_revision = None
        if current_revision is not None and current_revision == self._loop_msg_cache_revision:
            return self._loop_msg_cache_result
        # Synchronous fallback rebuild for sync callers.  Async callers should
        # use get_loop_messages() to avoid blocking the event loop.
        result = self._build_loop_messages_from_ce_sync()
        if current_revision is not None:
            self._loop_msg_cache_revision = current_revision
            self._loop_msg_cache_result = result
        return result

    async def get_loop_messages(self) -> list[LoopHumanMessage | LoopAIMessage]:
        """Async accessor for `loop_messages` that runs CE rebuild off-loop.

        Returns the memoized cache when the ledger revision is unchanged.  When
        a rebuild is needed, the CPU-bound `_build_loop_messages_from_ce_sync`
        runs in a worker thread via `asyncio.to_thread` so the event loop is
        not blocked — critical for large ledgers.

        When CE is not bound, returns the local cache directly (no thread hop).
        """
        if self._ce is None:
            return self._loop_messages_cache
        try:
            current_revision = self._ce.ledger.revision
        except Exception:
            current_revision = None
        if current_revision is not None and current_revision == self._loop_msg_cache_revision:
            return self._loop_msg_cache_result
        # Offload the synchronous CE rebuild to a worker thread so the event
        # loop is not blocked during large ledger scans.
        result = await asyncio.to_thread(self._build_loop_messages_from_ce_sync)
        if current_revision is not None:
            self._loop_msg_cache_revision = current_revision
            self._loop_msg_cache_result = result
        return result

    @property
    def step_results(self) -> list[StepExecutionRecord]:
        """Step execution results. When CE is bound, derived from CE StepDAG."""
        if self._ce is None:
            return self._step_results_cache
        return self._build_step_results_from_ce()

    @property
    def completed_step_ids(self) -> set[str]:
        """Set of completed step IDs. When CE is bound, derived from CE StepDAG."""
        if self._ce is None:
            return self._completed_step_ids_cache
        try:
            goal = self._ce.get_goal_sync(self._ce_goal_id)
            if goal is None:
                return set()
            return {sid for sid, n in goal.steps.nodes.items() if n.status == "completed"}
        except Exception:
            logger.warning("completed_step_ids property: CE query failed", exc_info=True)
            return self._completed_step_ids_cache

    def _build_loop_messages_from_ce_sync(self) -> list[LoopHumanMessage | LoopAIMessage]:
        """Convert CE ledger entries to Loop message types (synchronous).

        This is the CPU-bound worker that scans the CE ledger and converts
        each entry to a `LoopHumanMessage` or `LoopAIMessage`.  It should
        not be called directly from async contexts — use
        `await get_loop_messages()` which wraps this via
        `asyncio.to_thread` to avoid blocking the event loop.
        """
        from langchain_core.messages import AIMessage, HumanMessage

        result: list[LoopHumanMessage | LoopAIMessage] = []
        try:
            for msg, phase in self._ce.ledger.entries():
                if isinstance(msg, (LoopHumanMessage, LoopAIMessage)):
                    result.append(msg)
                elif isinstance(msg, HumanMessage):
                    result.append(
                        LoopHumanMessage(
                            content=msg.content,
                            phase=phase,
                            **{
                                k: v
                                for k, v in msg.model_dump().items()
                                if k
                                in (
                                    "thread_id",
                                    "iteration",
                                    "goal_summary",
                                    "workspace",
                                    "wave_id",
                                    "core_agent_message_id",
                                )
                                and v is not None
                            },
                        )
                    )
                elif isinstance(msg, AIMessage):
                    result.append(
                        LoopAIMessage(
                            content=msg.content,
                            phase=phase,
                            **{
                                k: v
                                for k, v in msg.model_dump().items()
                                if k
                                in ("thread_id", "iteration", "wave_id", "core_agent_message_id")
                                and v is not None
                            },
                        )
                    )
        except Exception:
            logger.warning("loop_messages property: CE query failed", exc_info=True)
            return self._loop_messages_cache
        return result

    def _build_step_results_from_ce(self) -> list[StepExecutionRecord]:
        """Map CE StepNode + StepExecution to StepExecutionRecord."""
        try:
            goal = self._ce.get_goal_sync(self._ce_goal_id)
            if goal is None:
                return []
            results = []
            for node in goal.steps.nodes.values():
                if node.execution is not None:
                    results.append(_step_node_to_result(node))
            return results
        except Exception:
            logger.warning("step_results property: CE query failed", exc_info=True)
            return self._step_results_cache

    def add_step_result(self, result: StepExecutionRecord) -> None:
        """Add step result and update completed set with bounded accumulation.

        When CE is bound, this is a no-op — CE writes (`complete_step`,
        `fail_step`) are the sole mutation path. When CE is not bound,
        writes to the local cache.

        Args:
            result: Step execution result
        """
        if self._ce is not None:
            return
        self._step_results_cache.append(result)
        if result.success:
            self._completed_step_ids_cache.add(result.step_id)
        # Trim old results to prevent unbounded memory growth
        if len(self._step_results_cache) > MAX_STEP_RESULTS_PER_GOAL:
            excess = len(self._step_results_cache) - MAX_STEP_RESULTS_PER_GOAL
            self._step_results_cache = self._step_results_cache[excess:]

    def dependency_completion_ids(self) -> set[str]:
        """Step IDs that satisfy `StepAction.dependencies` edges.

        Combines `completed_step_ids` with every successful `step_results` ID so
        cross-wave dependencies keep resolving after replans. Decomposed parents
        are included so a delegated step is never re-dispatched into a THREAD.

        Returns:
            Union of completed IDs for dependency checks.
        """
        historical = {r.step_id for r in self.step_results if r.success}
        return set(self.completed_step_ids) | historical | self.decomposed_step_ids()

    def decomposed_step_ids(self) -> set[str]:
        """Step IDs delegated to children by reconcile. Empty without CE."""
        if self._ce is None:
            return set()
        try:
            goal = self._ce.get_goal_sync(self._ce_goal_id)
        except Exception:
            logger.warning("decomposed_step_ids: CE query failed", exc_info=True)
            return set()
        if goal is None:
            return set()
        decomposed = goal.steps.decomposed_step_ids()
        return set(decomposed) if isinstance(decomposed, set | frozenset | list) else set()

    def known_plan_ids(self) -> set[str]:
        """Plan scope ids already used in this loop for replan prefix stripping."""
        ids: set[str] = set()
        if self.plan_id:
            ids.add(self.plan_id)
        for sid in self.dependency_completion_ids():
            prefix = _plan_id_prefix_from_step_id(sid)
            if prefix:
                ids.add(prefix)
        return ids

    def add_action_to_history(self, action: str) -> None:
        """Add action description to history with bounded accumulation.

        Args:
            action: Action description text
        """
        if action and action.strip():
            self.action_history.append(action.strip())
            # Trim old actions to prevent unbounded growth
            if len(self.action_history) > MAX_ACTION_HISTORY_PER_GOAL:
                self.action_history = self.action_history[-MAX_ACTION_HISTORY_PER_GOAL:]

    def get_recent_actions(self, n: int = 3) -> list[str]:
        """Get last N action descriptions.

        Args:
            n: Number of recent actions to retrieve

        Returns:
            List of last N actions (or all if fewer than N)
        """
        return self.action_history[-n:] if self.action_history else []

    def has_remaining_steps(self) -> bool:
        """Check if current decision has remaining steps.

        Returns:
            True if there are remaining steps
        """
        if not self.current_decision:
            return False
        return self.current_decision.has_remaining_steps(self.dependency_completion_ids())

    def trim_loop_messages(self) -> None:
        """Trim loop_messages to bounded size.

        When CE is bound, trimming is unnecessary — CE ledger is authoritative
        and the _build_loop_messages_from_ce_sync helper applies its own bound.
        When CE is not bound, trims the local cache.
        """
        if self._ce is not None:
            return
        if len(self._loop_messages_cache) > MAX_LOOP_MESSAGES_PER_GOAL:
            excess = len(self._loop_messages_cache) - MAX_LOOP_MESSAGES_PER_GOAL
            self._loop_messages_cache = self._loop_messages_cache[excess:]
            logger.debug(
                "Trimmed loop_messages from %d to %d (thread=%s)",
                len(self._loop_messages_cache) + excess,
                len(self._loop_messages_cache),
                self.thread_id[:16],
            )

    def trim_evidence_ledger(self) -> None:
        """Trim evidence_ledger to bounded size.

        Keeps the most recent evidence entries for plan validation.
        """
        if len(self.evidence_ledger) > MAX_EVIDENCE_LEDGER_PER_GOAL:
            excess = len(self.evidence_ledger) - MAX_EVIDENCE_LEDGER_PER_GOAL
            self.evidence_ledger = self.evidence_ledger[excess:]
            logger.debug(
                "Trimmed evidence_ledger from %d to %d",
                len(self.evidence_ledger) + excess,
                len(self.evidence_ledger),
            )

    def clear_goal_state(self) -> None:
        """Clear execution state after goal completion.

        Called by goal_completion node to reset state for the next query.
        Prevents task leakage where pending state from one query persists
        into the next.
        """
        # Clear decision and step state
        self.current_decision = None
        self.plan_id = None
        # RFC-624 Phase 4 Stage 2: Clear cache fields directly (not property returns).
        # When CE is bound, property reads from DAG so cache is irrelevant.
        # When CE is not bound (tests), cache needs to be cleared.
        self._completed_step_ids_cache.clear()
        self._step_results_cache.clear()

        # Clear evidence and working memory
        self.evidence_ledger.clear()
        self.evidence_summary = ""
        if self.working_memory is not None:
            try:
                self.working_memory.clear()
            except Exception:
                logger.debug("Failed to clear working_memory (thread=%s)", self.thread_id[:16])

        # Clear wave metrics
        self.last_wave_tool_call_count = 0
        self.last_wave_subagent_task_count = 0
        self.last_wave_hit_subagent_cap = False
        self.last_wave_hit_tool_budget = False
        self.last_wave_hit_identical_repeat = False
        self.last_wave_output_length = 0
        self.last_wave_error_count = 0

        # Clear circuit-breaker counters so a cancelled goal's dispatch counts
        # do not leak into the next goal. Although LoopState is freshly
        # constructed per goal, clearing here is defense-in-depth: any code
        # path that reuses the LoopState object across goals (e.g. interrupt
        # resume) gets a clean slate.
        self.step_dispatch_counts.clear()
        self.step_tool_calls_spent.clear()
        self.step_consecutive_empty.clear()
        self.step_failure_modes.clear()
        self.step_guided_retry_done.clear()
        self.step_guided_retry_messages.clear()
        self.step_todo_snapshots.clear()
        self.step_jev_verdicts.clear()

        # Clear prior progress digest
        self.prior_progress = None

        # Trim but don't fully clear loop_messages - keep recent context
        self.trim_loop_messages()

        # 补充：清理未绑定的dict，防止跨goal累积
        self.invoked_skill_bodies.clear()
        self.cached_mcp_resources.clear()

        logger.info(
            "Cleared goal state for thread=%s (iteration=%d)",
            self.thread_id[:16],
            self.iteration,
        )
