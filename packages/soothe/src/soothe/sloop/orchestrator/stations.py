"""StrangeLoop stem station IDs and Loop Graph channel schema."""

from __future__ import annotations

from typing import Any, Final, Literal, TypedDict

# --- Preprocess ---
INTAKE: Final = "intake"
ENTER_LOOP: Final = "enter_loop"

# --- Execute ---
EXECUTE: Final = "execute"
RECORD_PROGRESS: Final = "record_progress"

# --- Decompose work-queue (RFC-904) ---
DISPATCH: Final = "dispatch"
RECONCILE: Final = "reconcile"
ROOT_EVAL: Final = "root_eval"

# --- Complete ---
FINALIZE: Final = "finalize"
PLAN_REVIEW: Final = "plan_review"

# --- Sidecars ---
AWAIT_USER: Final = "await_user"
DELEGATE: Final = "delegate"

# Route payload values — station ids double as the route values every
# station emits into the graph channels; "fatal" is the only route literal
# without a station. Single source for every payload emit / router compare
# (previously raw literals at ~12 sites).
ROUTE_FATAL: Final = "fatal"

# Wire-stable deliverable phases (wire contract — do not rename).
PHASE_GOAL_COMPLETION: Final = "goal_completion"
PHASE_EXECUTE_STEP: Final = "execute_step"
PHASE_GOAL_INTERRUPTED: Final = "goal_interrupted"
PHASE_PREAMBLE: Final = "preamble"

# `after_record_route` values: the wire phase plays the goal-completion role.
AFTER_RECORD_ROUTES: frozenset[str] = frozenset({FINALIZE, PHASE_GOAL_COMPLETION})

# Ledger dual-read: historical plan-spine / intake ``phase`` tags (not live nodes).
# Writers after RFC-904 use live station ids / wire phases only.
PLANNING_LEDGER_PHASES: frozenset[str] = frozenset(
    {
        "evaluate",
        "generate_plan",
        "intake",
        "plan_assess",
        "plan_generate",
        "plan_gap_analysis",
        "intent_classify",
        "assess",
        "analyze_gaps",
        "continuation",
        "plan_review_action",
    }
)

INTAKE_LEDGER_PHASES: frozenset[str] = frozenset({INTAKE, "intent_classify"})

# --- Graph channel schema / route literals ---

_IterationOutcome = Literal["continue", "completed", "fatal", "max_iterations", "deferred"]
_IntentRoute = Literal["continue_loop", "wired_subagent"]
_DispatchRoute = Literal["execute", "root_eval", "fatal"]
_ReconcileRoute = Literal["dispatch", "root_eval"]
_RootEvalRoute = Literal["finalize", "dispatch"]
_ExecuteRoute = Literal["finalize"]


class LoopGraphState(TypedDict, total=False):
    """Channels merged between Loop Graph nodes."""

    last_outcome: _IterationOutcome | None
    intent_route: _IntentRoute | None
    dispatch_route: _DispatchRoute | None
    reconcile_route: _ReconcileRoute | None
    root_eval_route: _RootEvalRoute | None
    # Terminal fatal from EXECUTE (scratch unusable — no decision/plan_result).
    # route_after_execute terminalizes into FINALIZE instead of flowing through
    # record/reconcile, which would fatal on the same empty scratch.
    execute_route: _ExecuteRoute | None
    # IG-775: single typed projection target for the LoopRelay bridge.
    # Holds the serialized inbox (FIFO of captured clarifications + resume
    # tickets), the active origin, the pending answer slot, the serializable
    # subset of ``LoopPhaseScratch`` (plan_result/decision/plan_draft_*/etc.),
    # and an append-only audit log. Replaces the six former ad-hoc channels
    # (pending_clarification, pending_clarification_answer,
    # last_clarification_origin, clarification_queue,
    # clarification_resume_tickets, resume_ticket) so the relay is the single
    # reentrancy boundary (Rule 15).
    relay_state: dict[str, Any] | None
    # Resolved clarification Q&A for this goal run. Written by AWAIT_USER and
    # read by ROOT_EVAL so a human answer survives the park/resume boundary as
    # authoritative goal scope (Rule 15: channels, not scratch).
    clarification_history: list[dict[str, Any]] | None
    # Loop-scoped tool-approval allowlist. A human approval appends the
    # action signature; later matches auto-approve at the ``allowlist`` stage
    # so the approved call runs and retries are not re-prompted. Survives
    # AWAIT_USER and worker restarts via the checkpointer.
    tool_approval_allowlist: list[dict[str, Any]] | None
    after_record_route: Literal["finalize", "goal_completion", ""] | None
    interaction_mode: str | None  # "agent" | "ask" | "plan" | "bypass" — set by enter_loop
    # Plan-mode approve (Bug #3 fix): set True by ``handle_plan_mode_review_answer``
    # on approve so routers finalize the plan-mode goal (instead of grounding
    # onto its already-completed root). The finalize node reads the follow-on
    # exec signal from ctx.scratch and attaches it to the ``completed`` event;
    # the daemon enqueues the exec goal. Survives the AWAIT_USER round-trip.
    plan_approved_follow_on: bool | None
    # Plan-mode reject: set True to finalize the current goal without a
    # follow-on execution goal.
    plan_rejected_terminal: bool | None
    # Plan-mode Refine with comments: set True by ``handle_plan_mode_review_answer``
    # so ``node_plan_review`` (async) runs a refinement re-synthesis before
    # re-emitting the review. Ephemeral — consumed within the same node turn.
    plan_refinement_requested: bool | None


__all__ = [
    "AFTER_RECORD_ROUTES",
    "AWAIT_USER",
    "DELEGATE",
    "DISPATCH",
    "ENTER_LOOP",
    "EXECUTE",
    "FINALIZE",
    "INTAKE",
    "INTAKE_LEDGER_PHASES",
    "LoopGraphState",
    "PHASE_EXECUTE_STEP",
    "PLAN_REVIEW",
    "PHASE_GOAL_COMPLETION",
    "PHASE_GOAL_INTERRUPTED",
    "PHASE_PREAMBLE",
    "PLANNING_LEDGER_PHASES",
    "RECONCILE",
    "RECORD_PROGRESS",
    "ROOT_EVAL",
    "ROUTE_FATAL",
]
