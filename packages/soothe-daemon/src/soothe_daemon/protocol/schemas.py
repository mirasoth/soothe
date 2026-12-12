"""Pydantic param models for all protocol-1 message types."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator
from soothe.wire.codec import ConnectionInitParams as _SdkConnectionInitParams

__all__ = [
    # Base
    "ParamsBase",
    # Loop RPC
    "LoopNewParams",
    "LoopGetParams",
    "LoopListParams",
    "LoopDeleteParams",
    "LoopReattachParams",
    "LoopInputParams",
    "LoopMessagesParams",
    "LoopStateGetParams",
    "LoopStateUpdateParams",
    "LoopExecutionStateFetchParams",
    "LoopSetClarificationModeParams",
    "LoopDetachParams",
    "LoopFollowOnParams",
    "LoopHistoryFetchParams",
    "StreamResumeParams",
    # Job RPC
    "JobCreateParams",
    "JobStatusParams",
    "JobPauseParams",
    "JobResumeParams",
    "JobCancelParams",
    "JobDagParams",
    "JobGuidanceParams",
    # Daemon & config
    "DaemonStatusParams",
    "DaemonShutdownParams",
    "ConfigGetParams",
    "ConfigReloadParams",
    # Skills & models
    "SkillsListParams",
    "ModelsListParams",
    "InvokeSkillParams",
    "McpStatusParams",
    # Auth
    "AuthParams",
    "AuthRefreshParams",
    # Command
    "CommandParams",
    "CommandRequestParams",
    # Subscription / connection
    "SubscribeParams",
    "ConnectionInitParams",
    "DisconnectParams",
    "DeliveryAckParams",
    "DaemonInfoParams",
    "PingParams",
    "PongParams",
    # Cron RPC (RFC-229)
    "CronAddParams",
    "CronListParams",
    "CronShowParams",
    "CronCancelParams",
    # Registry
    "PARAMS_REGISTRY",
]

# Fields whose raw wire values the handler normalizes; keep them string-typed
# in the models without rejecting non-string client values at validation time.
_NORMALIZED_FIELDS = frozenset({"intake_scope", "clarification_mode"})


# ---------------------------------------------------------------------------
# Base models
# ---------------------------------------------------------------------------


class ParamsBase(BaseModel):
    """Base for all param models — allows extra fields for forward compat."""

    model_config = {"extra": "allow"}


class _NormalizingParams(ParamsBase):
    """Base for params whose wire values are normalized by the handler.

    Validation is deferred to the handler's normalizers so malformed values
    keep their specific error messages instead of a generic model error.
    """

    @model_validator(mode="before")
    @classmethod
    def _coerce_normalized_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        coerced: dict[str, Any] | None = None
        for field in _NORMALIZED_FIELDS & cls.model_fields.keys():
            value = data.get(field)
            if value is not None and not isinstance(value, str):
                if coerced is None:
                    coerced = dict(data)
                coerced[field] = str(value)
        return coerced if coerced is not None else data


class EmptyParams(ParamsBase):
    """Params model for messages that carry no required fields."""


# ---------------------------------------------------------------------------
# Loop RPC param models
# ---------------------------------------------------------------------------


class LoopNewParams(ParamsBase):
    """Params for method=loop_new, type=request."""

    workspace: str | None = None
    user_id: str | None = None
    client_workspace_id: str | None = None
    is_ephemeral: bool = False


class LoopGetParams(ParamsBase):
    """Params for method=loop_get, type=request."""

    loop_id: str = Field(..., min_length=1, description="Loop identifier")
    verbose: bool = Field(default=False, description="Include verbose details")


class LoopListParams(ParamsBase):
    """Params for method=loop_list, type=request."""

    status: str | None = None
    limit: int | None = Field(default=None, ge=1, le=200)
    filter: dict[str, Any] | None = Field(
        default=None,
        description="Optional filters: status, exclude_empty, workspace.",
    )


class LoopDeleteParams(ParamsBase):
    """Params for method=loop_delete, type=request."""

    loop_id: str = Field(..., min_length=1)


class LoopReattachParams(ParamsBase):
    """Params for method=loop_reattach, type=request."""

    loop_id: str = Field(..., min_length=1)


class LoopInputParams(_NormalizingParams):
    """Params for method=loop_input, type=request or notification."""

    loop_id: str = Field(..., min_length=1)
    content: str | dict[str, Any] = Field(..., description="User input text or structured content")
    preferred_subagent: str | None = None
    intake_scope: str | None = None  # minimal|simple|complex; handler validates/normalizes
    model: str | None = None  # Provider:model string; handler does the validation
    model_params: dict[str, Any] | None = None
    router_profile: str | None = None
    attachments: list[dict[str, str]] | None = None
    intent_hint: str | None = None
    response_schema: dict[str, Any] | None = None
    response_schema_name: str | None = None
    response_schema_strict: bool | None = None
    clarification_mode: str | None = None
    interaction_mode: str | None = None  # Handler normalizes to agent/ask/plan or None
    clarification_answer: bool = False
    clarification_answers: list[str] | None = None


class LoopMessagesParams(ParamsBase):
    """Params for method=loop_messages, type=request."""

    loop_id: str = Field(..., min_length=1)
    limit: int = Field(default=100, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class LoopStateGetParams(ParamsBase):
    """Params for method=loop_state_get, type=request."""

    loop_id: str = Field(..., min_length=1)
    keys: list[str] | None = None


class LoopStateUpdateParams(ParamsBase):
    """Params for method=loop_state_update, type=request."""

    loop_id: str = Field(..., min_length=1)
    values: dict[str, Any]


class LoopExecutionStateFetchParams(ParamsBase):
    """Params for method=loop_execution_state_fetch, type=request.

    Returns a focused execution-progress snapshot (plan, step_index,
    iteration, status) for the loop's bound checkpoint thread. Lighter than
    `loop_state_get` (which returns the full channel-value dict) — this RPC
    extracts only the fields a client needs to render a progress indicator.
    """

    loop_id: str = Field(..., min_length=1)


class LoopSetClarificationModeParams(ParamsBase):
    """Params for method=loop_set_clarification_mode, type=request.

    Hot-swap the agent mode on a running goal — swaps the live CoreAgent
    graph and clarification policy together. Only agent sub-modes
    (`auto`/`manual`/`bypass`) are hot-swappable; `plan`/`ask` apply next
    turn. Returns `{"applied": bool}` (`False` when no goal is running).
    """

    loop_id: str = Field(..., min_length=1)
    mode: str = Field(..., description="auto or manual")
    interaction_mode: str | None = Field(
        default=None,
        description="bypass to swap to the bypass graph; None keeps the default graph",
    )


class LoopHistoryFetchParams(ParamsBase):
    """Params for method=loop_history_fetch, type=request."""

    loop_id: str = Field(..., min_length=1)


class StreamResumeParams(ParamsBase):
    """Params for method=stream_resume, type=request."""

    loop_id: str = Field(..., min_length=1)
    last_seq: int = Field(..., ge=0, description="Replay frames strictly after this seq")


class LoopDetachParams(ParamsBase):
    """Params for method=loop_detach, type=request."""

    loop_id: str = Field(..., min_length=1)


class LoopFollowOnParams(ParamsBase):
    """Params for method=loop_follow_on, type=notification.

    Confirms or dismisses a parked user-confirmed handoff. The handler
    normalizes `as_mode` (agent default); the wire model enforces the
    required identifiers and the action/mode vocabularies.
    """

    loop_id: str = Field(..., min_length=1)
    follow_on_id: str = Field(..., min_length=1)
    action: Literal["confirm", "dismiss"]
    as_mode: Literal["agent", "plan"] | None = None


# ---------------------------------------------------------------------------
# Job RPC param models
# ---------------------------------------------------------------------------


class JobCreateParams(ParamsBase):
    """Params for method=job_create, type=request."""

    goal: str = Field(..., min_length=1, description="Job goal text")
    workspace: str | None = None
    user_id: str | None = None
    guidance: str | None = None
    intent_hint: str | None = None
    rail_id: str | None = None
    verification_rules: str | None = Field(
        default=None,
        description=(
            "Optional operator criteria stored on the root goal. "
            "Advisory for consensus; single-tenant daemon (no JOB_NOT_AUTHORIZED)."
        ),
    )


class JobStatusParams(ParamsBase):
    """Params for method=job_status, type=request."""

    job_id: str = Field(..., min_length=1)


class JobPauseParams(ParamsBase):
    """Params for method=job_pause, type=request."""

    job_id: str = Field(..., min_length=1)


class JobResumeParams(ParamsBase):
    """Params for method=job_resume, type=request."""

    job_id: str = Field(..., min_length=1)


class JobCancelParams(ParamsBase):
    """Params for method=job_cancel, type=request."""

    job_id: str = Field(..., min_length=1)


class JobDagParams(ParamsBase):
    """Params for method=job_dag, type=request."""

    job_id: str = Field(..., min_length=1)


class JobGuidanceParams(ParamsBase):
    """Params for method=job_guidance, type=request.

    The canonical field name for the guidance text is `content`.
    """

    job_id: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1, description="Guidance text")

    @model_validator(mode="after")
    def _ensure_content(self) -> JobGuidanceParams:
        if not self.content:
            raise ValueError("content is required")
        return self


# ---------------------------------------------------------------------------
# Daemon & config param models
# ---------------------------------------------------------------------------


class DaemonStatusParams(EmptyParams):
    """Params for method=daemon_status, type=request (no required fields)."""


class DaemonShutdownParams(EmptyParams):
    """Params for method=daemon_shutdown, type=request (no required fields)."""


class ConfigGetParams(ParamsBase):
    """Params for method=config_get, type=request."""

    section: str | None = None


class ConfigReloadParams(EmptyParams):
    """Params for method=config_reload, type=request (no required fields)."""


# ---------------------------------------------------------------------------
# Skills & models param models
# ---------------------------------------------------------------------------


class SkillsListParams(EmptyParams):
    """Params for method=skills_list, type=request (no required fields)."""


class ModelsListParams(EmptyParams):
    """Params for method=models_list, type=request (no required fields)."""


class InvokeSkillParams(_NormalizingParams):
    """Params for method=invoke_skill, type=request."""

    skill: str = Field(..., min_length=1)
    args: str = ""
    clarification_mode: str | None = None
    interaction_mode: str | None = None  # Handler normalizes to agent/ask/plan or None


class McpStatusParams(EmptyParams):
    """Params for method=mcp_status, type=request (no required fields)."""


# ---------------------------------------------------------------------------
# Auth param models
# ---------------------------------------------------------------------------


class AuthParams(ParamsBase):
    """Params for method=auth, type=request.

    `access_key` and `secret_key` are optional at the wire level so the
    handler can return a domain-specific `missing_credentials` error rather
    than a generic `-32602 INVALID_PARAMS`.
    """

    access_key: str = ""
    secret_key: str = ""


class AuthRefreshParams(ParamsBase):
    """Params for method=auth_refresh, type=request.

    `refresh_token` is optional at the wire level so the handler can return
    a domain-specific `missing_token` error.
    """

    refresh_token: str = ""


# ---------------------------------------------------------------------------
# Command param models
# ---------------------------------------------------------------------------


class CommandParams(ParamsBase):
    """Params for type=notification, method=slash_command."""

    cmd: str = Field(..., min_length=1)


class CommandRequestParams(ParamsBase):
    """Params for type=request, method=rpc_command."""


# ---------------------------------------------------------------------------
# Subscription & connection param models
# ---------------------------------------------------------------------------


class SubscribeParams(ParamsBase):
    """Params for type=subscribe, method=loop_events (protocol-1 envelope)."""

    loop_id: str = Field(..., min_length=1)
    stream_delivery: Literal["batch", "adaptive", "streaming"] = "adaptive"
    wire_tier: Literal["full", "progress"] = "full"


class ConnectionInitParams(_SdkConnectionInitParams):
    """Server-side params for type=connection_init (protocol-1 handshake).

    Subclasses the SDK wire model (the canonical field-definition source) and
    loosens all fields to optional: the daemon must tolerate clients that omit
    `client_version` / `client_name` / `accept_proto` / `capabilities`
    rather than reject the handshake. Field *names and types* stay in sync with
    the SDK model via inheritance; only optionality is overridden here.
    """

    client_version: str | None = None
    client_name: str | None = None
    accept_proto: list[str] | None = None
    capabilities: list[str] | None = None


class DisconnectParams(EmptyParams):
    """Params for type=disconnect / type=detach (no required fields)."""


class DeliveryAckParams(ParamsBase):
    """Params for method=delivery_ack, type=notification (stream drain)."""

    loop_id: str = Field(..., min_length=1)
    seq: int = Field(..., ge=0)


class DaemonInfoParams(EmptyParams):
    """Params for method=daemon_info, type=request (no required fields)."""


class TaskSnapshotParams(EmptyParams):
    """Params for method=task_snapshot, type=request (no required fields)."""


class PingParams(EmptyParams):
    """Params for type=ping (no required fields)."""


class PongParams(EmptyParams):
    """Params for type=pong (no required fields)."""


# ---------------------------------------------------------------------------
# Cron RPC param models (RFC-229)
# ---------------------------------------------------------------------------


class CronAddParams(ParamsBase):
    """Params for method=cron_add, type=request.

    Natural language scheduling request.
    """

    text: str = Field(..., min_length=1, description="Natural language scheduling request")
    priority: int | None = Field(default=None, ge=1, le=100)


class CronListParams(ParamsBase):
    """Params for method=cron_list, type=request."""

    status: str | None = None


class CronShowParams(ParamsBase):
    """Params for method=cron_show, type=request."""

    job_id: str = Field(..., min_length=1)


class CronCancelParams(ParamsBase):
    """Params for method=cron_cancel, type=request."""

    job_id: str = Field(..., min_length=1)


# ---------------------------------------------------------------------------
# Wire schema registry — maps (type, method_or_None) → params model.
#
# The key is ``(type, method)`` where ``method`` is ``None`` for non-envelope
# control types (``connection_init``, ``ping``, ``pong``).  For protocol-1
# envelope messages, the key is ``(type, method)`` — e.g.
# ``("request", "loop_get")``.  The daemon accepts envelope-form only; legacy
# flat-form messages are rejected at dispatch (RFC-450 §6.3).
# ---------------------------------------------------------------------------

PARAMS_REGISTRY: dict[tuple[str, str | None], type[BaseModel]] = {
    # -- Non-envelope control types (type-only) ---------------------------
    ("connection_init", None): ConnectionInitParams,
    ("ping", None): PingParams,
    ("pong", None): PongParams,
    # -- Protocol-1 envelope keys (type, method) --------------------------
    # Canonical RFC-450 §6.2 registry entries for the
    # ``{proto, type, method, params, id}`` envelope. The daemon accepts
    # envelope-form only; legacy flat-form messages are rejected at dispatch.
    ("request", "loop_new"): LoopNewParams,
    ("request", "loop_get"): LoopGetParams,
    ("request", "loop_list"): LoopListParams,
    ("request", "loop_delete"): LoopDeleteParams,
    ("request", "loop_reattach"): LoopReattachParams,
    ("request", "loop_detach"): LoopDetachParams,
    ("request", "loop_input"): LoopInputParams,
    ("notification", "loop_input"): LoopInputParams,
    ("request", "loop_messages"): LoopMessagesParams,
    ("request", "loop_state_get"): LoopStateGetParams,
    ("request", "loop_state_update"): LoopStateUpdateParams,
    ("request", "loop_execution_state_fetch"): LoopExecutionStateFetchParams,
    ("request", "loop_set_clarification_mode"): LoopSetClarificationModeParams,
    ("request", "loop_history_fetch"): LoopHistoryFetchParams,
    ("request", "stream_resume"): StreamResumeParams,
    ("request", "job_create"): JobCreateParams,
    ("request", "job_status"): JobStatusParams,
    ("request", "job_pause"): JobPauseParams,
    ("request", "job_resume"): JobResumeParams,
    ("request", "job_cancel"): JobCancelParams,
    ("request", "job_dag"): JobDagParams,
    ("request", "job_guidance"): JobGuidanceParams,
    ("request", "daemon_status"): DaemonStatusParams,
    ("request", "daemon_info"): DaemonInfoParams,
    ("request", "task_snapshot"): TaskSnapshotParams,
    ("request", "daemon_shutdown"): DaemonShutdownParams,
    ("request", "config_get"): ConfigGetParams,
    ("request", "config_reload"): ConfigReloadParams,
    ("request", "skills_list"): SkillsListParams,
    ("request", "invoke_skill"): InvokeSkillParams,
    ("request", "models_list"): ModelsListParams,
    ("request", "mcp_status"): McpStatusParams,
    ("request", "auth"): AuthParams,
    ("request", "auth_refresh"): AuthRefreshParams,
    ("request", "rpc_command"): CommandRequestParams,
    ("notification", "slash_command"): CommandParams,
    ("notification", "loop_follow_on"): LoopFollowOnParams,
    ("notification", "disconnect"): DisconnectParams,
    ("notification", "delivery_ack"): DeliveryAckParams,
    ("subscribe", "loop_events"): SubscribeParams,
    ("unsubscribe", None): DisconnectParams,
    # Cron RPC (RFC-229)
    ("request", "cron_add"): CronAddParams,
    ("request", "cron_list"): CronListParams,
    ("request", "cron_show"): CronShowParams,
    ("request", "cron_cancel"): CronCancelParams,
}
