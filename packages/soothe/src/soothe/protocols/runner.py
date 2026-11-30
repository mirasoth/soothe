"""Loop runner protocol definitions."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from soothe.goal_contracts import GoalDispatchContextBundle

from soothe.events import StreamChunk


@dataclass(frozen=True)
class GoalDispatchEnvelope:
    """Transient dispatch message for worker goal execution.

    This is a **wire message**, not a persistent entity. Created by the daemon
    scheduler when dispatching a goal to a subprocess worker, and consumed by
    the worker's `SootheRunner.astream(autopilot_job=...)` path.

    **Terminology note:**
    - "Job" in /Desktop UX = user-facing term for a **root Goal** (persistent)
    - `GoalDispatchEnvelope` here = transient dispatch **message** (not stored)

    Attached to `LoopRunRequest.autopilot_job` when present. The worker
    hydrates StrangeLoop from `merged_context` and executes `goal_description`,
    ignoring `LoopRunRequest.user_input`. When `None`, the worker runs
    solo-mode behavior — today's path, unchanged.

    Attributes:
        goal_id: Daemon's canonical goal id.
        goal_description: Frozen at dispatch time.
        merged_context: Pre-projected hydration bundle from the daemon's
            `ContextProjector`. Worker treats it as opaque.
        deadline_seconds: Wall-clock budget for this attempt; `None` = no cap.
        attempt: 1 on first dispatch, N on retry/backoff.
    """

    goal_id: str
    goal_description: str
    merged_context: GoalDispatchContextBundle
    deadline_seconds: float | None = None
    attempt: int = 1


@dataclass
class LoopRunRequest:
    """All parameters needed to run one agent loop in a subprocess.

    Includes thread/workspace binding for the run.

    Workspace resolution (`resolve_workspace_path()`):
        - `client_workspace` set → use that path directly, or map via
          `workspace_mapping` / config `workspace_mount` when absent locally.
        - else → `$SOOTHE_HOME/data/workspaces/<normalized_user_id>/ws_<hash>` where
          `normalized_user_id` is `anonymous` when `user_id` is empty, and
          hash uses `user_id` (or `""`) with `client_workspace_id` or `loop_id`.

    Autopilot extension (additive): when `autopilot_job` is set, this
    request is dispatched by the daemon scheduler; the worker
    branches to a hydrate-from-bundle path. When `None`, the worker runs
    today's solo-mode path. The `LoopRunnerProtocol.run` signature is
    unchanged.
    """

    loop_id: str
    thread_id: str
    user_input: str
    client_workspace: str | None = None
    user_id: str | None = None
    client_workspace_id: str | None = None
    workspace_mapping: dict[str, Any] | None = None
    preferred_subagent: str | None = None
    # Client-forced intake scope (``minimal``|``simple``|``complex``); skips the intake LLM.
    intake_scope: str | None = None
    model: str | None = None
    model_params: dict[str, Any] = field(default_factory=dict)
    # Loop-scoped chat-role overlay (``/model-router``); embedding stays process-active.
    router_profile: str | None = None
    # Worker pool timeout and cancellation support
    timeout_seconds: float | None = None
    # RFC-622: per-request clarification mode ("auto" / "manual" / None for daemon default)
    clarification_mode: str | None = None
    # Per-request CoreAgent interaction mode ("agent" / "ask" / "plan" / None for config default).
    # "ask" restricts the graph to read-only tools for this turn.
    # "plan" compiles a read-only plan-mode graph (same read-only constraints, plan-specific prompt).
    interaction_mode: str | None = None
    # RFC-622: when True, the runner treats ``user_input`` as the answer to the
    # loop's currently pending clarification interrupt and resumes the graph
    # via ``Command(resume=...)`` instead of starting a new turn. The runner
    # verifies via the loop's persisted ``pending_clarification`` state and
    # falls back to a normal turn when no clarification is pending.
    clarification_answer: bool = False
    # RFC-622: per-question answers paired with clarification_answer=True. When
    # provided, the runner resumes the graph with one answer per question
    # instead of broadcasting a single concatenated string. None falls back to
    # treating user_input as a single answer string (broadcast to all questions
    # if there are several).
    clarification_answers: list[str] | None = None
    # daemon auto-resume of an interrupted ``status=running`` goal.
    # Skips the chitchat fast-path, preserves ``recovery_valid_resume``, and
    # must not cancel the in-flight goal (unlike bare continue/resume keywords).
    resume_interrupted: bool = False
    # RFC-222 revised: set by daemon scheduler for autopilot-dispatched
    # goals. None for solo-mode requests (default).
    autopilot_job: GoalDispatchEnvelope | None = None
    # Bug #3: plan-mode approve auto-enqueues an exec goal carrying the approved
    # plan artifact path. The runner passes it to LoopState.approved_plan_path
    # so DISPATCH grounds the plan body (read from disk) onto the exec goal's
    # fresh root. None for normal goals.
    approved_plan_path: str | None = None
    # Unified goal follow-on: the handoff id stamped by the daemon's follow-on
    # enqueue branch. Marks the turn as a continuation of the goal that minted
    # the handoff (boundary lineage); None for normal goals.
    follow_on_id: str | None = None
    # RFC-231: builtin rail id → the runner forwards it to
    # ``StrangeLoop.run_with_progress(autopilot_rail_id=…)`` so a
    # ``LoopRailInterpreter`` is bound for this goal. Set by the
    # ``/autopilot [rail_name] <goal>`` slash command (loop-native path).
    autopilot_rail_id: str | None = None

    def resolve_workspace_path(self) -> str:
        """Absolute workspace path for `SootheRunner.astream(workspace=...)`."""
        from soothe.workspace.loop_workspace import resolve_loop_workspace

        return str(
            resolve_loop_workspace(
                loop_id=self.loop_id,
                client_workspace=self.client_workspace,
                user_id=self.user_id,
                client_workspace_id=self.client_workspace_id,
                workspace_mapping=self.workspace_mapping,
            )
        )


class LoopRunnerProtocol(Protocol):
    """Structural interface satisfied by all loop runner implementations.

    Consumers (`QueryEngine`, daemon scheduler) depend only on this
    interface. The concrete runtime — `LocalLoopRunner` (multiprocessing)
    or `RayLoopRunner` (Ray actor) — is selected by
    `soothe_daemon.runner.LoopRunnerFactory` based on `SootheDaemonConfig`.

    Cancel escalation: `cancel()` is cooperative and
    best-effort — it only lands at await points inside the running loop. Callers
    that must guarantee termination (goal cancel, deadline) follow up with
    `is_idle()` and, if still busy, `force_kill()`. This mirrors the
    query engine's `_cancel_loop` retry → idle-check → force-kill ladder.
    """

    async def run(self, request: LoopRunRequest) -> AsyncIterator[StreamChunk]:
        """Execute the loop; yield `StreamChunk` tuples until completion."""
        ...

    async def cancel(self) -> None:
        """Request cooperative cancellation of the running loop.

        Best-effort: signals the worker (cancel_event / actor flag) so the loop
        unwinds at its next await. Does not guarantee termination — a worker
        blocked in sync code or a long LLM call may not observe the signal.
        Pair with `is_idle()` / `force_kill()` when a guarantee is required.
        """
        ...

    async def is_idle(self) -> bool:
        """Return True if no loop for this runner is currently busy.

        `True` means either no worker is mapped to this `loop_id` or the
        mapped worker has returned to idle. Callers poll this after
        `cancel()` to decide whether to escalate to `force_kill()`.
        """
        ...

    async def force_kill(self, *, timeout: float = 10.0) -> None:
        """Force-terminate the worker running this loop's request.

        Guaranteed termination: SIGTERM then SIGKILL the worker process group
        (or hard-kill the Ray actor). Use only after cooperative `cancel()`
        fails to drive `is_idle()` True within a grace window. Releases the
        worker slot and routes a failure to any pending response so the stream
        consumer unblocks.
        """
        ...

    async def set_clarification_mode(
        self,
        mode: str,
        *,
        interaction_mode: str | None = None,
    ) -> bool:
        """Hot-swap the agent mode on the running goal.

        Swaps the live CoreAgent graph and rebuilds the clarification policy
        so the next execute wave uses the new mode without a new turn. Only
        agent sub-modes (`auto`/`manual`/`bypass`) are hot-swappable;
        `plan`/`ask` apply next turn.

        Returns `True` on a live goal, `False` when none is running.
        """
        ...


__all__ = [
    "GoalDispatchEnvelope",
    "LoopRunRequest",
    "LoopRunnerProtocol",
    "StreamChunk",
]
