"""Pydantic configuration models for Soothe."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

# Re-export facade — canonical source: soothe_nano.config.models
from soothe_nano.config.models import (  # noqa: F401
    MODEL_KNOWLEDGE_CUTOFFS,
    AgentRuntimeConfig,
    ClassifierConfig,
    CodeInterpreterConfig,
    ConsoleLoggingConfig,
    CoreAgentMiddlewareConfig,
    DeepxivToolsConfig,
    DurabilityProtocolConfig,
    EmbeddingProfile,
    FailureIntentConfig,
    FileLoggingConfig,
    FilesystemMiddlewareConfig,
    GeneralPurposeSubagentMode,
    GlobalHistoryConfig,
    HttpRequestsToolsConfig,
    LangfuseIntegrationConfig,
    LLMRateLimitConfig,
    LoopToolOutputConfig,
    MCPAuthHeaders,
    MCPServerConfig,
    MCPTransport,
    MemUConfig,
    ModelProviderConfig,
    ModelRole,
    ModelRouter,
    ObservabilityConfig,
    OptimizationConfig,
    PersistenceConfig,
    PlannerProtocolConfig,
    PluginConfig,
    PolicyProtocolConfig,
    PostgresPoolConfig,
    ProgressiveMCPConfig,
    ProgressiveSkillsConfig,
    ProgressiveToolsConfig,
    ProtocolsConfig,
    ReportOutputConfig,
    RoleRoutingConfig,
    RouterProfile,
    SandboxConfig,
    SecurityConfig,
    ShellToolsConfig,
    SqliteRuntimeConfig,
    StructuredPlanConfig,
    SubagentConfig,
    ThreadLoggingConfig,
    ToolCallLimitConfig,
    ToolConfig,
    ToolRetryConfig,
    ToolsConfig,
    ToolTimeoutConfig,
    UIConfig,
    UpdateConfig,
    VectorStoreProviderConfig,
    VectorStoreRouter,
    WebSearchConfig,
    WorkspaceMountConfig,
    get_knowledge_cutoff,
    parse_model_specs,
)
from soothe_nano.config.models import (
    AgentConfig as NanoAgentConfig,
)
from soothe_nano.protocols.routing import TaskComplexity

from soothe.config.constants import (
    DEFAULT_LOOKUP_CONVERGENCE_THRESHOLD,
    DEFAULT_LOOKUP_SERIAL_WAVE_STREAK,
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_MAX_REDISPATCH_PER_STEP,
    DEFAULT_MAX_TOOL_CALLS_PER_STEP,
    DEFAULT_TOOL_BUDGET_SCOPE,
    DEFAULT_TOOL_CALL_BUDGET_BY_COMPLEXITY,
    GOAL_COMPLETION_REPORT_MAX_CHARS,
    GOAL_COMPLETION_REPORT_MAX_MESSAGES,
    GOAL_COMPLETION_REPORT_MAX_PER_MESSAGE_CHARS,
    TOOL_BUDGET_SCOPES,
)

ExecuteDeliverableAssessMode = Literal["auto", "always", "never"]


class AssistantIdentity(BaseModel):
    """Configurable assistant persona for identity blocks and intake replies."""

    creator: str = Field(
        default="",
        description=(
            "Optional attribution rendered as 'invented by {creator}' in identity "
            "blocks. Empty (default) omits the byline entirely."
        ),
    )
    role_description: str = Field(
        default="a helpful AI assistant",
        description="Short role clause rendered after the assistant name.",
    )
    vendor_denylist: list[str] = Field(
        default_factory=lambda: [
            "Claude",
            "ChatGPT",
            "Gemini",
            "Anthropic",
            "OpenAI",
            "Google",
        ],
        description="Model/vendor names the assistant must never claim to be.",
    )


class NotifyTargetConfig(BaseModel):
    """One delivery destination for job lifecycle notify.

    `kind` selects the sink address space (`email`, `feishu_chat_id`,
    `feishu_open_id`, `webhook_url`, …).
    """

    kind: str = Field(description="Address space / sink target kind")
    to_address: str = Field(description="Recipient address in that space")


class NotifyEventsConfig(BaseModel):
    """Which job-root lifecycle intents to emit.

    All events are enabled by default; add a kind string to `disabled`
    to suppress it.
    """

    disabled: set[str] = Field(
        default_factory=set,
        description="Notify kinds to suppress (e.g. {'sla.overdue'}). "
        "All kinds are enabled by default.",
    )

    def is_enabled(self, kind: str) -> bool:
        """True when `kind` is not in the disabled denylist."""
        return kind not in self.disabled


class EmailNotifySinkConfig(BaseModel):
    """Outbound SMTP settings for `EmailNotifySink` (not IMAP chat)."""

    enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = Field(
        default="",
        description="SMTP username; plain string or ${ENV_VAR}",
    )
    smtp_password: str = Field(
        default="",
        description="SMTP password; plain string or ${ENV_VAR}",
    )
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    from_address: str = ""
    connect_timeout_seconds: float = Field(default=30.0, gt=0)
    max_retries: int = Field(default=2, ge=0, le=5)
    rate_limit_seconds: float = Field(
        default=5.0,
        ge=0.0,
        le=300.0,
        description="Minimum seconds between sends to the same recipient "
        "(per job+kind+address key); 0 disables rate-limiting",
    )
    targets: list[NotifyTargetConfig] = Field(default_factory=list)


class WebhookNotifySinkConfig(BaseModel):
    """HTTP POST URLs keyed by intent kind (`job_completed`, …)."""

    enabled: bool = False
    urls: dict[str, str | None] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=15.0, gt=0)


class FeishuNotifySinkConfig(BaseModel):
    """Feishu/Lark IM notify sink (Phase 1 stub; live send follow-up)."""

    enabled: bool = False
    app_id: str = Field(
        default="",
        description="Feishu app id; plain string or ${ENV_VAR}",
    )
    app_secret: str = Field(
        default="",
        description="Feishu app secret; plain string or ${ENV_VAR}",
    )
    targets: list[NotifyTargetConfig] = Field(default_factory=list)


class NotifySinksConfig(BaseModel):
    """Pluggable delivery sinks registered by the daemon NotifyDispatcher."""

    email: EmailNotifySinkConfig = Field(default_factory=EmailNotifySinkConfig)
    webhook: WebhookNotifySinkConfig = Field(default_factory=WebhookNotifySinkConfig)
    feishu: FeishuNotifySinkConfig = Field(default_factory=FeishuNotifySinkConfig)


class SlaConfig(BaseModel):
    """SLA monitoring thresholds for overdue gap items.

    When enabled, the watchdog tick scans active goals for unresolved gap
    items that have persisted past these thresholds. Set a tier to `0`
    to disable it.
    """

    enabled: bool = False
    warning_seconds: int = Field(
        default=3600,
        ge=0,
        description="Seconds before first warning alert for unresolved gaps (default 1h).",
    )
    critical_seconds: int = Field(
        default=7200,
        ge=0,
        description="Seconds before critical (error) alert (default 2h). Must be >= warning_seconds.",
    )
    breach_seconds: int = Field(
        default=14400,
        ge=0,
        description="Seconds before final breach alert (default 4h). Must be >= critical_seconds.",
    )

    @model_validator(mode="after")
    def _validate_tier_order(self) -> SlaConfig:
        """Ensure critical >= warning and breach >= critical (when both > 0)."""
        w, c, b = self.warning_seconds, self.critical_seconds, self.breach_seconds
        if c > 0 and w > 0 and c < w:
            msg = f"critical_seconds ({c}) must be >= warning_seconds ({w})"
            raise ValueError(msg)
        if b > 0 and c > 0 and b < c:
            msg = f"breach_seconds ({b}) must be >= critical_seconds ({c})"
            raise ValueError(msg)
        return self


class AutopilotNotifyConfig(BaseModel):
    """Job lifecycle notify push.

    Host router emits channel-agnostic intents; daemon sinks deliver
    (email, webhook, Feishu, …).
    """

    enabled: bool = False
    suspend_after_seconds: int = Field(
        default=2700,
        ge=60,
        description="Emit job.suspended_timeout after this many seconds suspended",
    )
    suspend_escalation_multiplier: float = Field(
        default=2.0,
        ge=1.0,
        le=10.0,
        description="Multiply suspend_after_seconds by this factor to escalate "
        "severity from warning to error (e.g. 2.0 means 2x threshold = error)",
    )
    dedup_ttl_seconds: int = Field(
        default=86400,
        ge=0,
        description="TTL for dedup keys in seconds; 0 means no expiry (keys persist "
        "indefinitely). Prevents stale dedup keys from suppressing legitimate "
        "re-notifications for long-running jobs.",
    )
    events: NotifyEventsConfig = Field(default_factory=NotifyEventsConfig)
    targets: list[NotifyTargetConfig] = Field(
        default_factory=list,
        description="Global default targets; sinks may add their own",
    )
    sinks: NotifySinksConfig = Field(default_factory=NotifySinksConfig)
    sla: SlaConfig = Field(
        default_factory=SlaConfig,
        description="SLA monitoring thresholds for overdue gap items.",
    )


class RailConfig(BaseModel):
    """Loop-native rail and goal-execution configuration.

    Holds fields consumed by the loop-native path (LoopRail selection,
    intake scope, engine recovery budgets).
    """

    # === Orchestration budgets (loop-native) ===
    max_send_backs: int = Field(default=3, ge=1, le=10)
    max_engine_recoveries: int = Field(
        default=2,
        ge=0,
        le=10,
        description=(
            "Max engine-driven recoveries per failed goal (deadlock/health "
            "backstop). Separate from max_send_backs."
        ),
    )

    default_rail: str | None = Field(
        default=None,
        description=(
            "Optional LoopRail id applied when submit omits rail_id and the "
            "workspace has no .soothe/rails/.rail-default. Empty/None = no rail."
        ),
    )

    rail_auto_pick: bool = Field(
        default=True,
        description=(
            "When True and submit omits rail_id, run structured LLM auto-pick "
            "over the merged LoopRail catalog before workspace/config defaults."
        ),
    )
    rail_auto_pick_min_confidence: float = Field(
        default=0.6,
        ge=0.0,
        le=1.0,
        description="Minimum confidence to accept an LLM rail pick or abstain.",
    )
    rail_auto_pick_model_role: ModelRole | None = Field(
        default=None,
        description=("Router model role for rail auto-pick. Null uses the think role."),
    )
    rail_auto_pick_timeout_s: float = Field(
        default=120.0,
        ge=1.0,
        le=300.0,
        description="Timeout seconds for the rail auto-pick LLM call.",
    )
    rail_auto_pick_deny: list[str] = Field(
        default_factory=list,
        description=(
            "Extra rail ids excluded from auto-pick candidates (still selectable "
            "via explicit rail_id / --rail). Rails with YAML `auto_pick: false` "
            "are omitted without listing them here."
        ),
    )
    rail_auto_pick_max_candidates: int = Field(
        default=32,
        ge=1,
        le=128,
        description=(
            "If filtered catalog size exceeds this, skip LLM and use deterministic fallbacks."
        ),
    )
    rail_auto_pick_skip_if_workspace_default: bool = Field(
        default=False,
        description=(
            "When True and workspace .rail-default exists, skip LLM and use "
            "the marker (operator-pinned workspace)."
        ),
    )
    rail_auto_pick_abstain_overrides_defaults: bool = Field(
        default=True,
        description=(
            "When True, high-confidence LLM abstain (rail_id null) skips "
            ".rail-default and default_rail."
        ),
    )
    rail_pause_auto_clarify: bool = Field(
        default=True,
        description=(
            "When True, LoopRail pause_for_user runs Veritas auto-clarification "
            "before CE-suspending the job root. PROCEED skips suspend and fires "
            "user_intervention; defer/deny keeps suspend. When False, always suspend."
        ),
    )

    # Forced StrangeLoop intake scope for dispatched goals (RFC-630 / loop_input).
    # null (default) = intake classification; minimal|simple|complex skip the intake LLM.
    intake_scope: Literal["minimal", "simple", "complex"] | None = Field(
        default=None,
        description=(
            "Forced StrangeLoop intake scope for dispatched goals "
            "(minimal|simple|complex). Null (default) lets the loop classify "
            "intake. Set simple/minimal/complex to skip the intake LLM."
        ),
    )

    # === Lifecycle reclamation ===
    # Tearing down a goal's runtime resources (spawned background processes,
    # slice worktrees) when the goal reaches a terminal state so jobs do not
    # leak grandchildren or stale worktrees. The drain runs in the runner
    # before the completion chunk is emitted; worktree recycle runs on merge
    # and on job completion.
    lifecycle_drain_grace_seconds: float = Field(
        default=2.0,
        ge=0.0,
        description=(
            "Grace period (SIGTERM → SIGKILL) when draining a goal's "
            "spawned background processes at completion/cancel."
        ),
    )
    lifecycle_worktree_recycle_enabled: bool = Field(
        default=True,
        description=(
            "When True (default), remove slice/job worktrees under "
            ".soothe/worktrees/ once their branch is merged or the job "
            "completes. Set False to retain worktrees for forensics."
        ),
    )

    # === Cancel escalation (RFC-222 H8 revised) ===
    # Goal cancel / deadline paths first request cooperative cancellation
    # (`runner.cancel()`), then poll `runner.is_idle()`; if the worker
    # does not go idle within the retry budget, escalate to
    # `runner.force_kill()` so a worker blocked mid-LLM-call or in sync code
    # is guaranteed terminated rather than orphaned. Mirrors the query engine's
    # `_cancel_loop` ladder (SootheDaemonConfig.cancel_* knobs).
    cancel_retry_count: int = Field(
        default=3,
        ge=1,
        le=10,
        description=(
            "Cooperative-cancel retry attempts before escalating to force-kill "
            "on goal cancel / deadline."
        ),
    )
    cancel_retry_interval_seconds: float = Field(
        default=2.0,
        ge=0.1,
        le=30.0,
        description=(
            "Base seconds between cooperative-cancel retries; exponential "
            "backoff is applied (same scheme as the query engine)."
        ),
    )
    cancel_force_kill_timeout_seconds: float = Field(
        default=10.0,
        ge=1.0,
        le=60.0,
        description=(
            "Seconds to wait for worker process death during force-kill after "
            "cooperative cancel fails."
        ),
    )

    # === Job lifecycle notify (consumed by daemon notify router) ===
    webhooks: dict[str, str | None] = Field(default_factory=dict)
    notify: AutopilotNotifyConfig = Field(
        default_factory=AutopilotNotifyConfig,
        description="Job lifecycle multi-channel notify push",
    )


class ContextProjectionConfig(BaseModel):
    """Bounds for GoalDispatchContextBundle merging.

    The ContextProjector unions parent contributions, deduplicates, and
    truncates to these caps.
    """

    max_findings: int = Field(default=20, ge=1, le=200)
    max_effects: int = Field(default=50, ge=1, le=500)
    max_plan_steps: int = Field(default=30, ge=1, le=300)
    context_retention_hours: int = Field(default=168, ge=1)
    max_context_entries: int = Field(default=1000, ge=0)


class WorkspaceReservationConfig(BaseModel):
    """Workspace-prefix conflict gate config."""

    enabled: bool = True
    strict_overlap: bool = True


class LoopWorkingMemoryConfig(BaseModel):
    """Agentic loop working memory scratchpad.

    Large entries spill under `SOOTHE_HOME/data/threads/{thread_id}/working_memory/`.
    """

    enabled: bool = Field(default=True, description="Enable working memory")
    max_inline_chars: int = Field(
        default=4000,
        ge=400,
        le=100_000,
        description="Max chars for working-memory block in Reason prompt",
    )
    max_entry_chars_before_spill: int = Field(
        default=1500,
        ge=200,
        le=50_000,
        description="Spill step output to disk under SOOTHE_HOME/data/threads/{thread_id}/working_memory/ when longer than this",
    )


class PlanPromptLedgerConfig(BaseModel):
    """Caps for ledger copies sent to plan-assess / plan-generate.

    Use `0` for unlimited (full ledger, no copies).
    """

    plan_ledger_max_messages: int = Field(
        default=GOAL_COMPLETION_REPORT_MAX_MESSAGES,
        ge=0,
        le=500,
        description="Max ledger messages tail for plan prompts (0 = unlimited)",
    )
    plan_ledger_max_total_chars: int = Field(
        default=GOAL_COMPLETION_REPORT_MAX_CHARS,
        ge=0,
        le=2_000_000,
        description=("Max total extracted characters for plan ledger projection (0 = unlimited)"),
    )
    plan_ledger_max_message_chars: int = Field(
        default=GOAL_COMPLETION_REPORT_MAX_PER_MESSAGE_CHARS,
        ge=0,
        le=500_000,
        description=(
            "Max extracted characters per ledger message in plan projection (0 = unlimited)"
        ),
    )
    preamble_max_turns: int = Field(
        default=12,
        ge=0,
        le=50,
        description=(
            "Max ancestor (user/ai) preamble turns projected into intake, execute, "
            "and synthesis prompts (0 = disable preamble projection)"
        ),
    )
    prior_goal_tail: int = Field(
        default=0,
        ge=0,
        le=1000,
        description=(
            "Max prior-goal terminal units projected into intake and synthesis "
            "prompts (0 = unlimited, project all prior-goal terminal units)"
        ),
    )


class ExecutePromptLedgerConfig(BaseModel):
    """Caps for execute-step CoreAgent ledger projection."""

    cross_goal_completion_tail: int = Field(
        default=0,
        ge=0,
        le=1000,
        description=(
            "Prior-goal completion units at goal boundary "
            "(0 = unlimited, project all; negative = disable Slice A)"
        ),
    )
    predecessor_max_messages: int = Field(
        default=96,
        ge=0,
        le=500,
        description="Max predecessor execute_step ledger rows for Slice B (0 = unlimited)",
    )
    execute_ai_ledger_max_tokens: int = Field(
        default=65536,
        ge=0,
        le=100_000,
        description=(
            "Max tokens for execute_step AI rows at ledger write time via langchain "
            "trim_messages (0 = store full text)"
        ),
    )


class LoopCheckpointConfig(BaseModel):
    """Loop checkpoint and recovery configuration.

    Args:
        progressive: Save checkpoint after each step/goal completion.
        auto_resume_on_start: Auto-resume incomplete solo loops on daemon start.
        auto_resume_max_loops: Max loops to auto-resume concurrently at startup.
        auto_resume_max_age_hours: Skip incomplete loops older than this many hours.
        auto_resume_clarifications: How to treat clarification-parked loops
            (`skip` = leave parked for a human; `reannounce` = resume graph
            so clarification is re-emitted without auto-answering).
    """

    progressive: bool = True
    # IG-807: on by default so a restarted daemon re-enters incomplete
    # loops from checkpoint instead of parking them for a manual continue.
    auto_resume_on_start: bool = True
    auto_resume_max_loops: int = Field(default=16, ge=1, le=64)
    auto_resume_max_age_hours: float = Field(default=24.0, ge=0.0, le=720.0)
    auto_resume_clarifications: Literal["skip", "reannounce"] = "skip"


class LoopCheckpointAsyncConfig(BaseModel):
    """Async checkpoint write configuration.

    Checkpoint writes are always coalesced and non-blocking. PostgreSQL uses
    the process-scoped persistence writer; SQLite uses a per-manager flush worker.
    """

    flush_interval: float = Field(
        default=5.0,
        ge=1.0,
        le=60.0,
        description="Periodic forced write interval (seconds). Bounds crash data loss window.",
    )
    close_timeout_seconds: float = Field(
        default=30.0,
        ge=1.0,
        le=300.0,
        description="Bounded wait for checkpoint flush during StrangeLoopStateManager.close()",
    )
    durable_flush_timeout: float = Field(
        default=10.0,
        ge=1.0,
        le=120.0,
        description="Bounded wait for durable goal-boundary checkpoint flush",
    )


class LoopConcurrencyConfig(BaseModel):
    """Loop execution concurrency and scheduling controls.

    Goal fan-out is owned by the daemon scheduler.
    """

    max_parallel_steps: int = Field(
        default=3,
        ge=0,
        description="Max concurrent plan steps per batch; 0=unlimited; multiple batches per execute",
    )
    max_parallel_subagents: int = Field(
        default=3, ge=0, description="Maximum parallel subagents (0=unlimited)"
    )
    global_max_llm_calls: int = Field(
        default=3,
        ge=0,
        description="Max concurrent active LLM streams across parallel steps (0=unlimited). "
        "Defaults to max_parallel_steps; set lower to reduce LLM stream contention.",
    )
    step_parallelism: Literal["sequential", "dependency", "max"] = Field(
        default="dependency", description="Step scheduling strategy"
    )
    max_parallel_tools: int = Field(
        default=99, ge=0, description="Maximum concurrent tool calls per thread (0=unlimited)"
    )
    checkpoint: LoopCheckpointAsyncConfig = Field(
        default_factory=LoopCheckpointAsyncConfig,
        description="Async checkpoint write configuration",
    )


class OutputStreamingConfig(BaseModel):
    """Configuration for output streaming behavior.

    Controls how goal_completion synthesis and other assistant outputs are
    delivered from daemon to client. Three delivery modes: `batch`
    (single-shot), `adaptive` (stream then block-buffer), `streaming`
    (raw passthrough).
    """

    mode: Literal["batch", "adaptive", "streaming"] = Field(
        default="adaptive",
        description=(
            "Delivery mode. batch: buffer entire goal_completion and emit one frame "
            "at strange_loop.completed. adaptive: stream until adaptive_threshold_chars, "
            "then emit block-sized AIMessageChunk frames. streaming: raw passthrough "
            "at the LLM's native generation rate (no buffering)."
        ),
    )
    streaming_interval_ms: int = Field(
        default=100,
        ge=50,
        le=1000,
        description=(
            "Daemon WebSocket batching interval (milliseconds). "
            "Phase 3: 100ms default for TUI clients (faster perceived response); "
            "use 300 for headless consumers to reduce network overhead."
        ),
    )
    tui_flush_interval_ms: int = Field(
        default=200,
        ge=50,
        le=1000,
        description="TUI markdown stream flush interval (milliseconds)",
    )
    tui_first_flush_interval_ms: int = Field(
        default=50,
        ge=10,
        le=500,
        description=(
            "TUI flush interval for the first tokens of a reply (milliseconds). "
            "Gives fast perceived first-token, then switches to tui_flush_interval_ms "
            "after ~500 chars."
        ),
    )
    adaptive_threshold_chars: int = Field(
        default=500,
        ge=100,
        le=10000,
        description=(
            "Cumulative chars at which adaptive switches from per-chunk streaming "
            "to chunked-streaming (block-buffered) goal_completion delivery"
        ),
    )
    adaptive_block_chars: int = Field(
        default=500,
        ge=128,
        le=16384,
        description=(
            "Chars per intermediate block in adaptive chunked-streaming phase "
            ". Higher values reduce frame count; lower values smooth UX. "
            "Default 500 aligns with adaptive_threshold_chars so the first block "
            "after cutover is the same size as one streamed chunk window."
        ),
    )
    adaptive_block_interval_ms: int = Field(
        default=250,
        ge=50,
        le=2000,
        description=(
            "Max milliseconds between intermediate block flushes in adaptive "
            "chunked-streaming phase. Time-based fallback so slow streams "
            "still show progress before adaptive_block_chars accumulates."
        ),
    )
    file_output_threshold_chars: int = Field(
        default=0,
        ge=0,
        le=100000,
        description="Chars threshold to write goal_completion to file",
    )
    file_output_preview_chars: int = Field(
        default=500,
        ge=0,
        le=5000,
        description="Preview chars when output saved to file",
    )
    file_output_dir: str | None = Field(
        default=None,
        description="Directory for output files (default: current workspace root/.soothe/output)",
    )
    message_coalesce_enabled: bool = Field(
        default=True,
        description="Coalesce plain assistant AIMessageChunk text before WebSocket broadcast",
    )
    tool_batch_enabled: bool = Field(
        default=True,
        description="Debounce tool invocation metadata into tool_call_updates_batch events",
    )
    tool_batch_interval_ms: int = Field(
        default=500,
        ge=50,
        le=1000,
        description="Debounce window for tool_call_updates_batch (milliseconds)",
    )
    suppress_redundant_stream_tool_updates: bool = Field(
        default=True,
        description="Suppress soothe.stream.tool_call.update when covered by a pending batch",
    )
    emit_complete_stream_tool_updates: bool = Field(
        default=False,
        description=(
            "Skip the daemon-batch redundancy filter and emit "
            "soothe.stream.tool_call.update events with complete args "
            "(enable for direct stream consumers without the daemon)"
        ),
    )
    skip_redundant_tool_message_wire: bool = Field(
        default=True,
        description="Suppress empty ToolMessage wire frames (keep false for full wire debug)",
    )


class ContextEngineConfig(BaseModel):
    """Context Engine integration for StrangeLoop.

    Always active; replaces PlanManager, LoopWorkingMemory, and
    GoalContextManager as the internal state backend. The persistence
    backend follows `persistence.default_backend`.
    """


class CompletionRulesConfig(BaseModel):
    """Declarative completion heuristics."""

    dag_dependency_threshold: int = Field(default=3, ge=1)
    low_success_rate_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    simple_ledger_direct_max_steps: int = Field(default=3, ge=1)
    linear_chain_max_depth: int = Field(
        default=3,
        ge=1,
        le=10,
        description=(
            "Max dependency chain depth for ledger_direct eligibility when the "
            "DAG is a linear chain (no parallel branches, no decomposition children)."
        ),
    )
    ledger_direct_max_tool_calls: int = Field(
        default=50,
        ge=0,
        description=(
            "Max tool calls in the last execute wave for ledger_direct eligibility "
            "(0 = no cap; structural gate only)"
        ),
    )
    ledger_direct_passthrough_max_tool_calls: int = Field(
        default=4,
        ge=0,
        description=(
            "Max tool calls for a single deliverable leaf to skip report validation "
            "and pass its step recap straight through (0 disables the passthrough)"
        ),
    )


class ScenarioRulesConfig(BaseModel):
    """Declarative scenario classifier fast-path rules."""

    skip_llm_when_single_step: bool = True
    skip_llm_when_all_failed: bool = True
    high_step_count_threshold: int = Field(default=4, ge=2)
    low_evidence_volume_threshold: int = Field(default=2000, ge=0)


class StrangeLoopRulesConfig(BaseModel):
    """Declarative StrangeLoop routing and completion rules."""

    completion: CompletionRulesConfig = Field(default_factory=CompletionRulesConfig)
    scenario: ScenarioRulesConfig = Field(default_factory=ScenarioRulesConfig)


class DecomposeLoopConfig(BaseModel):
    """Recursive step decomposition budgets."""

    max_depth: int = Field(
        default=3,
        ge=1,
        le=20,
        description=(
            "Max action-lineage decomposition depth per goal (kind=eval audit tiers do not count)."
        ),
    )
    max_steps: int = Field(
        default=30,
        ge=1,
        le=500,
        description="Max total StepNodes per goal (including superseded).",
    )
    max_waves: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Max recursive action-dispatch waves for the decompose path.",
    )
    max_branch_root: int = Field(
        default=5,
        ge=1,
        le=50,
        description="Max children per root-level decompose_task proposal.",
    )
    max_branch_inner: int = Field(
        default=3,
        ge=1,
        le=50,
        description="Max children per non-root decompose_task proposal.",
    )
    root_split_nudge: bool = Field(
        default=True,
        description=(
            "inject the parallel nudge when the finish-vs-split "
            "verdict on a DAG root is a trusted split."
        ),
    )
    recheck_tool_calls: int = Field(
        default=10,
        ge=0,
        le=100,
        description=(
            "re-run finish-vs-split after every N tool completions in a step; 0 disables re-checks."
        ),
    )
    max_rechecks_per_step: int = Field(
        default=2,
        ge=0,
        le=10,
        description="bound on mid-step finish-vs-split re-checks per step.",
    )
    split_hint_threshold_pct: float = Field(
        default=0.60,
        ge=0.0,
        le=0.95,
        description=(
            "context-pressure split hint fires at this fraction "
            "of the context window limit; 0 disables the hint."
        ),
    )
    quality_ring_size: int = Field(
        default=20,
        ge=1,
        le=100,
        description="bounded ring of DecomposeQuality records per goal.",
    )


class EvalLoopConfig(BaseModel):
    """Coverage Eval thread limits."""

    max_eval_rounds: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Maximum Eval coverage rounds per goal.",
    )


class PceLoopConfig(BaseModel):
    """Proactive Coverage Evaluation monitor limits."""

    enabled: bool = Field(
        default=True,
        description="Enable the PCE monitor (signal-only goal DAG observer).",
    )
    tool_call_interval: int = Field(
        default=25,
        ge=1,
        le=500,
        description="Tool calls per active step between PCE milestone passes.",
    )
    elapsed_milestone_s: int = Field(
        default=600,
        ge=30,
        le=86400,
        description="Elapsed seconds per step between PCE milestone passes.",
    )
    min_pass_interval_s: int = Field(
        default=30,
        ge=1,
        le=3600,
        description="Minimum interval between PCE evaluation passes (debounce).",
    )
    max_passes_per_goal: int = Field(
        default=20,
        ge=1,
        le=200,
        description="Maximum PCE evaluation passes per goal.",
    )
    max_llm_escalations_per_goal: int = Field(
        default=5,
        ge=0,
        le=50,
        description="Maximum PCE LLM escalation passes per goal.",
    )
    signal_ring_size: int = Field(
        default=20,
        ge=1,
        le=100,
        description="CoverageSignal ring bound per goal.",
    )
    gate_settle_timeout_s: int = Field(
        default=20,
        ge=0,
        le=120,
        description=(
            "Bounded wait at the ROOT_EVAL gate for in-flight PCE boundary "
            "passes, so completion signals land before the gate reads them "
            "(0 disables)."
        ),
    )


class LoopDebugConfig(BaseModel):
    """Static LangGraph breakpoints on the StrangeLoop graph (ops/debug).

    Station names (e.g. `execute`, `dispatch`, `finalize`) validated at graph
    compile time; unknown names are dropped with a warning. The graph pauses
    before/after the listed stations each time they run; the next turn
    resumes from the paused node. Requires a durable checkpointer.
    """

    interrupt_before: list[str] = Field(
        default_factory=list,
        description="Station names to pause before.",
    )
    interrupt_after: list[str] = Field(
        default_factory=list,
        description="Station names to pause after.",
    )

    def is_active(self) -> bool:
        """True when any static breakpoint is configured."""
        return bool(self.interrupt_before or self.interrupt_after)


class StrangeLoopConfig(BaseModel):
    """Configuration for agent loop execution mode.

    Consolidates agentic behavior fields and loop execution controls.
    """

    enabled: bool = Field(
        default=True,
        description="Enable agent loop mode",
    )

    max_iterations: int = Field(
        default=DEFAULT_MAX_ITERATIONS,
        description=(
            "Maximum StrangeLoop iterations per run. Shared by interactive loops and "
            "Autopilot workers (Autopilot has no separate max_iterations)."
        ),
        ge=1,
        le=500,
    )

    max_subagent_tasks_per_wave: int = Field(
        default=4,
        description="Max completed subagent `task` tool results per Execute wave (0 = no limit)",
        ge=0,
        le=20,
    )

    max_step_retries: int = Field(
        default=2,
        description=(
            "Max eval-boundary reset/re-plan retries for failed steps at ROOT_EVAL. "
            "Applies in read-only modes (plan, ask) and normal agent mode; each reset "
            "re-dispatches the step on its existing core-agent thread. 0 disables."
        ),
        ge=0,
        le=10,
    )

    step_retry_max_attempts: int = Field(
        default=5,
        description=(
            "Max automatic in-execution retry attempts for a failed step within a "
            "single dispatch (model pool exhaustion, tool errors, exceptions). Each "
            "retry re-enters the step's existing fork thread so prior tool calls and "
            "session history are preserved. 0 disables in-execution retry; the "
            "eval-boundary reset path (max_step_retries) still applies afterwards."
        ),
        ge=0,
        le=10,
    )

    step_retry_backoff_base_seconds: float = Field(
        default=2.0,
        description=(
            "Base delay in seconds for the exponential backoff between step retry "
            "attempts (delay = base * 2^(attempt-1) + jitter, capped by "
            "step_retry_backoff_max_seconds). Retries wait for LLM-stream capacity "
            "before re-attempting so a degraded model pool is not piled onto."
        ),
        ge=0,
        le=300,
    )

    step_retry_backoff_max_seconds: float = Field(
        default=30.0,
        description="Upper bound in seconds for the step-retry backoff delay.",
        ge=0,
        le=600,
    )

    general_purpose_subagent: GeneralPurposeSubagentMode = Field(
        default="off",
        description=(
            "General-purpose subagent mode. `off` (default) disables GP for StrangeLoop "
            "hosts; `full` registers a single GP variant with full filesystem access; "
            "`readonly` restricts it to read-only tools (ls, read_file, file_info, glob, "
            "grep) with write-deny permissions (research-only delegation; mutations happen "
            "via DISPATCH→EXECUTE); `per_step` registers both variants and a host "
            "middleware routes full GP on agent-mode steps (incl. Eval) and read-only GP "
            "on plan/ask steps. `full` registers only the full variant, so the plan/ask "
            "redirect has no target (the redirected call fails to resolve); use `per_step` "
            "or `readonly` when plan/ask steps should delegate to GP. Propagated to nano "
            "`agent.runtime.general_purpose_subagent`."
        ),
    )

    max_tool_calls_per_step: int = Field(
        default=DEFAULT_MAX_TOOL_CALLS_PER_STEP,
        description=(
            "Max tool results consumed per execute step from the CoreAgent Act stream "
            "for steps whose task complexity is unknown; steps with a known complexity "
            "use tool_call_budget_by_complexity (0 = unlimited)"
        ),
        ge=0,
        le=10_000,
    )

    tool_call_budget_by_complexity: dict[str, int] = Field(
        default_factory=lambda: dict(DEFAULT_TOOL_CALL_BUDGET_BY_COMPLEXITY),
        description=(
            "Per-complexity override of max_tool_calls_per_step, keyed by task "
            "complexity (minimal, simple, complex). Defaults scale with expected "
            "work: minimal 100, simple 300, complex 500 (matching the flat "
            "max_tool_calls_per_step fallback). Omitted keys keep their defaults; "
            "0 = unlimited for that complexity."
        ),
    )

    @field_validator("tool_call_budget_by_complexity")
    @classmethod
    def _validate_tool_call_budget_by_complexity(cls, value: dict[str, int]) -> dict[str, int]:
        allowed = {tier.value for tier in TaskComplexity}
        merged = {**DEFAULT_TOOL_CALL_BUDGET_BY_COMPLEXITY, **value}
        folded = {key.strip().lower(): cap for key, cap in merged.items()}
        for key, cap in folded.items():
            if key not in allowed:
                msg = f"tool_call_budget_by_complexity keys must be {sorted(allowed)}; got {key!r}"
                raise ValueError(msg)
            if not 0 <= cap <= 10_000:
                msg = f"tool_call_budget_by_complexity[{key!r}] must be 0..10000; got {cap}"
                raise ValueError(msg)
        return folded

    max_redispatch_per_step: int = Field(
        default=DEFAULT_MAX_REDISPATCH_PER_STEP,
        description=(
            "Max dispatches one step may receive within a goal run before the "
            "re-dispatch breaker trips. Counts every dispatch, including ones "
            "that reported success without being consumed by the plan DAG."
        ),
        ge=1,
        le=100,
    )

    tool_budget_scope: str = Field(
        default=DEFAULT_TOOL_BUDGET_SCOPE,
        description=(
            "Scope of the per-step tool-call budget. `per_goal` spends the cap "
            "across every dispatch of a step in a goal run; `per_dispatch` "
            "re-grants the full cap to each dispatch."
        ),
    )

    @field_validator("tool_budget_scope")
    @classmethod
    def _validate_tool_budget_scope(cls, value: str) -> str:
        folded = value.strip().lower()
        if folded not in TOOL_BUDGET_SCOPES:
            msg = f"tool_budget_scope must be one of {list(TOOL_BUDGET_SCOPES)}; got {value!r}"
            raise ValueError(msg)
        return folded

    tool_budget_count_subgraph: bool = Field(
        default=True,
        description=(
            "Whether tool calls executed inside subagents and compiled "
            "subgraphs draw down the per-step tool budget. Disable to "
            "budget only root-graph tool calls."
        ),
    )

    lookup_convergence_threshold: int = Field(
        default=DEFAULT_LOOKUP_CONVERGENCE_THRESHOLD,
        description=(
            "Inject a converge hint when a step's read-only lookup calls (ls, glob, grep, "
            "read_file) cross each multiple of this count; 0 disables the hint."
        ),
        ge=0,
        le=500,
    )

    lookup_serial_wave_streak: int = Field(
        default=DEFAULT_LOOKUP_SERIAL_WAVE_STREAK,
        description=(
            "Inject a batching hint after this many consecutive model responses each "
            "making a single read-only lookup call with the same tool; 0 disables the hint."
        ),
        ge=0,
        le=50,
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_nano_middleware_keys(cls, data: Any) -> Any:
        """Keep nano middleware knobs out of `agent.loop`."""
        if not isinstance(data, dict):
            return data
        banned_middleware = (
            "tool_output",
            "tool_call_limit",
            "tool_retry",
            "tool_timeout",
            "llm_rate_limit",
        )
        found_mw = [key for key in banned_middleware if key in data]
        if found_mw:
            joined = ", ".join(found_mw)
            raise ValueError(f"agent.loop keys moved to nano.yml agent.middleware: {joined}")
        if "dispatch_timeout_seconds" in data:
            raise ValueError(
                "agent.loop.dispatch_timeout_seconds removed; use dispatch_idle_seconds"
            )
        return data

    dispatch_idle_seconds: float = Field(
        default=240.0,
        description=(
            "Deadlock detector: max seconds of stream inactivity when no root-level "
            "tool is pending — i.e. the gap waiting for the LLM to produce its next "
            "chunk after the last tool result. Resets on every real chunk. When it "
            "fires, the step is retried up to dispatch_retry_max times before "
            "failing. Retries use progressive extension: each retry extends the idle "
            "deadline (attempt n uses base × dispatch_idle_backoff_factor^n, capped "
            "at dispatch_idle_backoff_cap_seconds), giving the LLM more time to "
            "recover from transient stalls on subsequent attempts. Default 240s, "
            "tuned for long-running goal execution where auto-recovery is preferable "
            "to fast failure."
        ),
        ge=0,
        le=86_400,
    )

    execute_action_retry_max: int = Field(
        default=1,
        description=(
            "Extra Execute passes when the step deliverable gate reports incomplete (0 = disabled)"
        ),
        ge=0,
        le=5,
    )

    dispatch_retry_max: int = Field(
        default=5,
        description=(
            "Max retries when dispatch_idle_seconds fires (0 = no retry, step fails "
            "on first timeout). Retries reuse the LangGraph checkpoint so prior tool "
            "results are preserved. Each retry extends the idle deadline via "
            "progressive extension (base × dispatch_idle_backoff_factor^n, capped "
            "at dispatch_idle_backoff_cap_seconds) and includes an inter-retry "
            "backoff sleep with jitter for network stall recovery. Default 5, tuned "
            "for long-running goal execution."
        ),
        ge=0,
        le=10,
    )

    dispatch_idle_backoff_factor: float = Field(
        default=1.25,
        ge=1.0,
        le=4.0,
        description=(
            "Per-retry multiplier for the dispatch idle deadline. Attempt n uses "
            "dispatch_idle_seconds × factor^n (capped by "
            "dispatch_idle_backoff_cap_seconds). Values > 1.0 extend the deadline "
            "on each retry — the escalating-wait behavior that gives the LLM "
            "progressively more time to recover from transient stalls before the "
            "step fails. Default 1.25; set 2.0 for a 30s→60s→120s→240s-style ramp "
            "(scaled to the configured base)."
        ),
    )

    dispatch_idle_backoff_cap_seconds: float = Field(
        default=600.0,
        ge=1.0,
        le=86_400,
        description=(
            "Ceiling on the progressively extended dispatch idle deadline, so a "
            "misbehaving provider cannot stall a step indefinitely. Default 600s "
            "(10 min) per attempt."
        ),
    )

    execute_min_answer_chars: int = Field(
        default=20,
        description="Minimum final assistant text length for execute deliverable satisfaction",
        ge=0,
        le=500,
    )

    execute_deliverable_assess: ExecuteDeliverableAssessMode = Field(
        default="auto",
        description=(
            "Fast LLM step-deliverable assess: auto when structural checks are inconclusive, "
            "always on incomplete, never (structural only)"
        ),
    )

    step_completion_report_max_words: int = Field(
        default=50,
        description="Target word limit for execute-step completion cognition summaries (LLM prompt only)",
        ge=5,
        le=100,
    )

    step_completion_report_max_chars: int = Field(
        default=10000,
        description="Max characters for the detailed execute-step ledger report",
        ge=200,
        le=20000,
    )

    ledger_max_archived_entries: int = Field(
        default=2000,
        ge=0,
        description="Compacted ledger entries retained in persistence snapshots (0 = unlimited)",
    )

    step_brief_hydration_enabled: bool = Field(
        default=True,
        description=(
            "When true, dependent steps with vague full_description are hydrated "
            "between execute waves using predecessor evidence (LLM when available)."
        ),
    )

    context_window_limit: int = Field(
        default=200_000,
        description="Model context window token limit for percentage calculation",
        ge=10_000,
        le=1_000_000,
    )

    # RFC-224: Automatic context window management
    context_overflow_threshold_pct: float = Field(
        default=0.80,
        ge=0.5,
        le=0.95,
        description=(
            "Percentage of context_window_limit at which automatic "
            "in-place compaction is triggered."
        ),
    )
    """Trigger threshold for context compaction (0.80 = 80%)."""

    max_consecutive_compact_failures: int = Field(
        default=3,
        ge=1,
        le=10,
        description=(
            "Circuit-breaker threshold for auto-compaction. After this many "
            "consecutive compaction failures (exception or None result) across "
            "waves, auto-compact stops attempting and surfaces the error to the "
            "planner for context reduction (drop old tool results, summarize "
            "history). Prevents compaction death-spirals that burn API calls."
        ),
    )

    token_continuation_enabled: bool = Field(
        default=True,
        description=(
            "When True, the Act stream loop detects max_tokens truncation "
            "(stop_reason == 'max_tokens' or finish_reason == 'length') and "
            "re-invokes the model with a 'continue' nudge so long-form output "
            "completes across multiple LLM hops. Diminishing-returns detection "
            "stops continuation when a hop produces fewer than "
            "token_continuation_min_delta tokens after 3+ continuations."
        ),
    )

    token_continuation_max: int = Field(
        default=5,
        ge=0,
        le=20,
        description=(
            "Maximum number of continuation hops per Act-stream pass when "
            "token_continuation_enabled is True. 0 disables continuation."
        ),
    )

    token_continuation_min_delta: int = Field(
        default=500,
        ge=1,
        le=10_000,
        description=(
            "Minimum output_tokens a continuation hop must produce to be "
            "considered worthwhile. After 3+ continuations, a hop below this "
            "threshold stops further continuation (diminishing returns)."
        ),
    )

    todo_continuation_max: int = Field(
        default=8,
        ge=0,
        le=20,
        description=(
            "Maximum continuation turns injected on the same step thread after "
            "an ask_user clarification answer while its todo list still has "
            "unfinished items. 0 disables todo continuation."
        ),
    )

    output_streaming: OutputStreamingConfig = Field(
        default_factory=OutputStreamingConfig,
        description="Output streaming configuration",
    )

    working_memory: LoopWorkingMemoryConfig = Field(
        default_factory=LoopWorkingMemoryConfig,
        description="Loop working memory",
    )

    report_output: ReportOutputConfig = Field(
        default_factory=ReportOutputConfig,
        description="Terminal/file behavior for synthesized goal reports",
    )

    plan_prompt_ledger: PlanPromptLedgerConfig = Field(
        default_factory=PlanPromptLedgerConfig,
        description="Plan-phase ledger projection limits; zeros = full ledger passthrough",
    )

    execute_prompt_ledger: ExecutePromptLedgerConfig = Field(
        default_factory=ExecutePromptLedgerConfig,
        description="Execute-step CoreAgent ledger projection",
    )

    checkpoint: LoopCheckpointConfig = Field(
        default_factory=LoopCheckpointConfig,
        description="Progressive checkpoint persistence and startup resume",
    )

    concurrency: LoopConcurrencyConfig = Field(
        default_factory=LoopConcurrencyConfig,
        description="Parallelism caps and step scheduling strategy",
    )

    debug: LoopDebugConfig = Field(
        default_factory=LoopDebugConfig,
        description="Static graph breakpoints for ops/debug step-through",
    )

    goal_synthesis_model_role: ModelRole = Field(
        default="fast",
        description=(
            "Router model role for goal-completion synthesis streaming. Falls back "
            "to the default spec when the fast role is not configured or fails to "
            "instantiate."
        ),
    )

    goal_synthesis_idle_seconds: float = Field(
        default=60.0,
        ge=0,
        description=(
            "Max seconds the goal-completion synthesis stream may emit nothing "
            "before the idle watchdog re-dispatches a fresh stream or falls back "
            "to the summary stub (0 disables the guard; explicitly configured "
            "values always win). Unlike dispatch_idle_seconds (execute-graph "
            "deadlock watchdog), synthesis runs no tools, so this is a pure "
            "first-token/inter-chunk latency budget. When the field is not "
            "configured and a non-fast synthesis model role is pinned, the "
            "dispatch deadlock budget is used instead — slow heavy models must "
            "not lose their report to the fast-role latency budget."
        ),
    )

    context_engine: ContextEngineConfig = Field(
        default_factory=lambda: ContextEngineConfig(),
        description="Context Engine integration",
    )

    rules: StrangeLoopRulesConfig = Field(
        default_factory=StrangeLoopRulesConfig,
        description="Declarative completion and scenario thresholds",
    )

    decompose: DecomposeLoopConfig = Field(
        default_factory=DecomposeLoopConfig,
        description="Recursive step decomposition budgets.",
    )
    eval: EvalLoopConfig = Field(
        default_factory=EvalLoopConfig,
        description="Coverage Eval thread limits.",
    )
    pce: PceLoopConfig = Field(
        default_factory=PceLoopConfig,
        description="Proactive Coverage Evaluation monitor limits.",
    )


# ---------------------------------------------------------------------------
# RFC-622 §9b: Multi-stage tool-approval pipeline config
# (defined before ClarificationConfig so the field type resolves)
# ---------------------------------------------------------------------------


class ToolApprovalRule(BaseModel):
    """One deny or allow rule for tool-action approval.

    Pattern syntax (adapted from Claude Code's `shellRuleMatching`):

    `"exact"` — exact string match (e.g. `"git status"`)
    `"prefix:*"` — prefix match (e.g. `"grep:*"` matches `"grep -r foo"`)
    `"wildcard*"` — wildcard match, `*` = any sequence (e.g. `"pytest*"`)

    Path patterns support `**` recursive matching via `pathspec`
    (gitignore-style). The `<workspace>` token expands to the per-request
    workspace root from `LoopStateView.workspace_summary`.
    """

    tool: Literal["edit_file", "write_file", "delete", "run_command"]
    pattern: str


def _default_deny_rules() -> list[ToolApprovalRule]:
    """Default deny rules — user-defined overrides only.

    The built-in rules migrated into nano's severity-tiered
    registry (`command.restricted.*` at `high`, sensitive system paths at
    `critical` on write). Only user-configured rules belong here; they are
    absolute rejects across all modes.
    """
    return []


class DynamicRulesConfig(BaseModel):
    """Loop-scoped dynamic-rule layer for the tool-approval gate.

    When enabled, veritas approves of L1-unresolved calls mint loop-scoped
    grants (command-prefix for `run_command`, exact signature for path
    tools) so repeated shapes clear the gate with zero model calls.
    """

    enabled: bool = True
    grant_cap: int = Field(default=256, ge=1, le=4096)
    """Upper bound on gate grant records per loop (oldest evicted)."""


class InlineGateConfig(BaseModel):
    """`AutoModeMiddleware` inline tool-approval gate config.

    The gate evaluates every gated tool call in its `after_model` hook:
    deny-rule and safety rejects resolve inline (error `ToolMessage`, no
    interrupt); human-decision cases emit the standard `action_requests`
    interrupt; everything else executes silently.
    """

    enabled: bool = True
    tools: list[Literal["edit_file", "write_file", "delete", "run_command"]] = Field(
        default_factory=lambda: ["edit_file", "write_file", "delete", "run_command"]
    )
    active_in_bypass: bool = False
    """Whether deny rules still reject in bypass interaction mode.

    `False` (default) permits all tool calls in bypass mode. Set to `True`
    to keep deny rules absolute even in bypass.
    """


class AskUserGateConfig(BaseModel):
    """`AskUserGateMiddleware` inline veritas fast-path config.

    When enabled and clarification mode is `auto`, the gate runs veritas
    inline on `ask_user` calls. Without an attached human it answers
    confident questions inline (synthetic `ToolMessage`, zero interrupts).
    With an attached human the confident answer is proposed to the human
    instead: the call is deferred to the station with a `gate_deferred`
    marker carrying `auto_answer`, so veritas never runs twice and the human
    gets a confirm window. Model, prompt, context depth, and the confidence
    threshold reuse the existing `agent.veritas` /
    `agent.clarification.auto_min_confidence` values.
    """

    enabled: bool = True


class ToolApprovalConfig(BaseModel):
    """Deny-list-first tool-approval config.

    Two stages: deny rules → safety checks. Any action not matching a deny
    rule or failing a safety check is auto-approved in auto mode. In manual
    mode, non-matching actions defer to the human relay.
    """

    enabled: bool = True

    manual_scope: Literal["all", "ambiguous_only"] = "all"
    """Which tool actions reach the human in manual clarification mode.

    Deny/safety stages always auto-reject dangerous actions in any mode, and
    allowlist matches (prior human approval) never re-ask. `all` (default)
    asks the human for every remaining tool action; `ambiguous_only`
    auto-approves rule-unresolved actions so only safety escalations reach
    the human.
    """
    deny_rules: list[ToolApprovalRule] = Field(default_factory=_default_deny_rules)
    """User-defined absolute reject rules. Built-ins live in nano's
    severity-tiered registry; only explicitly configured
    rules are evaluated here."""
    inline_gate: InlineGateConfig = Field(default_factory=InlineGateConfig)
    dynamic_rules: DynamicRulesConfig = Field(default_factory=DynamicRulesConfig)


class ClarificationConfig(BaseModel):
    """Configuration for the clarification relay.

    Only structured `ask_user` LangGraph interrupts are detected. Plain-text
    questions in assistant messages are NOT treated as clarifications —
    callers that want a clarification must emit an `ask_user` interrupt.
    """

    auto_min_confidence: float = Field(default=0.65, ge=0.0, le=1.0)
    """Below this confidence, `AutoClarificationPolicy` treats the result as a
    failure and applies the fallback path (TUI: degrade to manual; autopilot:
    retry). Shared by the ask_user middleware gate and the station policy."""

    auto_confirm_timeout_s: float = Field(default=10.0, ge=0.0)
    """Seconds a confident veritas answer is *proposed* to an attached human
    before it applies. The surface preselects the proposal and
    counts down; any edit stops the timer and turns the request into a human
    gate. `0` disables the window: the veritas answer applies immediately.
    Ignored without an attached human (autopilot)."""

    degrade_to_manual_on_failure: bool = True
    """When True and a human is attached (TUI), route *all* veritas failures
    (low confidence, structured output failure, answer-was-question, explicit
    defer) to the interactive TUI relay (auto→manual upgrade) instead of a hard
    defer. The user sees an ask widget and can answer manually. Ignored for
    autopilot (headless) runs — see `autopilot_retry_on_fail`."""

    autopilot_retry_on_fail: bool = False
    """When True and no human is attached (autopilot), veritas failures return a
    synthetic retry answer instead of parking the goal. The honest
    "(no answer available — veritas deferred)" sentinel is fed back to the
    CoreAgent as the tool result, prompting the LLM to try a different
    action. When False (default), veritas failures hard-defer
    (the goal parks in `awaiting_clarification` status) so a later-attached
    human (reconnect / channel reply) decides — closing the silent
    question-swallowing hole. Enable only for progress-over-pause unattended
    workloads."""

    default_mode: Literal["auto", "manual"] = "auto"
    """Mode used when a request payload does not specify `clarification_mode`.

    `auto` (default) routes tool-approval through the deny-list pipeline:
    deny → safety → default-approve. Only actions matching a deny rule or
    failing a safety check are blocked. `manual` routes all tool actions
    through the TUI relay (interactive policy). Autopilot always forces
    `auto` regardless of this setting.
    """

    tool_approval: ToolApprovalConfig = Field(default_factory=ToolApprovalConfig)
    """Multi-stage tool-approval pipeline. When enabled,
    deterministic deny → safety → allow stages resolve most tool_approval
    interrupts without an LLM. Veritas remains the final guard for ambiguous
    cases."""

    ask_user_gate: AskUserGateConfig = Field(default_factory=AskUserGateConfig)
    """Inline veritas fast path for `ask_user` calls in auto mode.
    Confident answers resolve inline (no interrupt, no graph hop); defer /
    failure questions carry a `gate_deferred` marker so the station skips
    its veritas call and routes straight to the human relay, retry
    sentinel, or hard defer."""


class VeritasConfig(BaseModel):
    """Configuration for the veritas auto-answerer subagent."""

    model_role: Literal["default", "fast", "think", "image", "ocr", "embedding"] = "think"
    """Which `ModelRole` to use for veritas calls; defaults to `think`."""

    max_context_steps: int = Field(default=8, ge=0)
    """How many recent step outputs to include in the veritas user prompt."""

    max_retries: int = Field(default=2, ge=0)
    """Max retry attempts for transient infrastructure failures (rate limit,
    timeout, connection error). `StructuredOutputError` (model output
    malformed) still defers immediately. Set to `0` to disable retries."""

    retry_backoff_seconds: float = Field(default=2.0, ge=0.0)
    """Base backoff for exponential retry (`backoff * 2**attempt`)."""

    coerced_confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    """Confidence value assigned when the model returns answers but omits
    `confidence`."""

    decision_fast_path: DecisionFastPathConfig = Field(
        default_factory=lambda: DecisionFastPathConfig()
    )
    """Calibrated decision-model fast path inside the answerer:
    Jev first, LLM second."""


class DecisionFastPathConfig(BaseModel):
    """Calibrated decision-model fast path for the veritas answerer.

    When enabled, approval-shaped requests (those carrying an
    `action_requests` subject) are first classified by the calibrated
    model. Trusted allow/reject verdicts resolve inline with zero LLM
    calls; trusted escalates and everything unusable (untrusted /
    unavailable / no subject) fall through to the LLM leg. Provider and
    trust parameters come from the shared `classifier` block (nano).
    """

    enabled: bool = True


class SkillifyConfig(BaseModel):
    """Configuration for the daemon-shared Skillify semantic skill search service."""

    enabled: bool = False
    model_role: ModelRole = Field(
        default="embedding",
        description="Router model role used for Skillify embedding calls.",
    )
    warehouse_paths: list[str] = Field(
        default_factory=list,
        description=(
            "Extra SKILL.md roots for vector indexing. "
            "Defaults (~/.soothe/skills and ~/.agents/skills) are always prepended when absent."
        ),
    )
    index_collection: str = "soothe_skillify"
    index_interval_seconds: int = 300
    retrieval_top_k: int = 10


class CronConfig(BaseModel):
    """Configuration for the cron service.

    Natural language scheduled job submission for Autopilot.
    """

    max_jobs: int = Field(default=100, ge=1, le=1000, description="Max scheduled jobs per user")
    poll_interval: int = Field(
        default=60, ge=10, le=3600, description="Monitoring tick interval in seconds"
    )
    extraction_model: Literal["default", "fast", "think", "image", "ocr", "embedding"] = Field(
        default="fast", description="LLM role for NL extraction"
    )
    extraction_timeout: int = Field(
        default=30, ge=5, le=120, description="Extraction timeout in seconds"
    )
    default_priority: int = Field(default=50, ge=1, le=100, description="Default job priority")
    timezone: str = Field(
        default="local",
        description=(
            "Timezone for cron/at wall-clock schedules: 'local' (system), 'UTC', "
            "or an IANA name such as 'Asia/Shanghai'"
        ),
    )
    enable_builtin_jobs: bool = Field(
        default=True,
        description=("When true, seed built-in recurring maintenance jobs on startup."),
    )


class AgentConfig(NanoAgentConfig):
    """Host agent configuration: nano CoreAgent fields plus orchestration overlays.

    Adds StrangeLoop/rail/clarification/veritas and goal-completion behavior
    on top of nano `AgentConfig` (identity, protocols, runtime, middleware).
    """

    assistant_identity: AssistantIdentity = Field(
        default_factory=AssistantIdentity,
        description="Configurable persona: creator, role, vendor denylist.",
    )
    """Configurable assistant identity for prompt blocks and intake replies."""

    rail: RailConfig = Field(
        default_factory=RailConfig,
        description="Loop-native rail selection and goal-execution configuration",
    )
    """Loop-native rail/goal-execution tuning (selection, intake scope, recovery budgets)."""

    loop: StrangeLoopConfig = Field(
        default_factory=StrangeLoopConfig,
        description="StrangeLoop configuration (unified agentic+execution)",
    )
    """Internal tuning for the agent loop execution mode."""

    clarification: ClarificationConfig = Field(
        default_factory=ClarificationConfig,
        description="Clarification relay configuration",
    )
    """How CoreAgent clarification questions are routed (manual TUI vs auto/veritas)."""

    veritas: VeritasConfig = Field(
        default_factory=VeritasConfig,
        description="Veritas auto-answerer configuration",
    )
    """Settings for the intent-grounded clarification answerer."""
