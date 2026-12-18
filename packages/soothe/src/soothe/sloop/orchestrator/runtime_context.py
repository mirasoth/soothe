"""Mutable runtime bundle for LangGraph Strange Loop nodes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from soothe.sloop.state.checkpoint import StrangeLoopCheckpoint
from soothe.sloop.state.execution_checkpoint import GoalIndexEntry
from soothe.sloop.state.schemas import (
    AgentDecision,
    FollowOn,
    LoopState,
    PlanResult,
)
from soothe.sloop.state.sloop_manager import (
    StrangeLoopStateManager,
)
from soothe.sloop.state.status_vocabulary import (
    STATUS_AWAITING_CLARIFICATION,
    map_ce_to_index_status,
)

if TYPE_CHECKING:
    from soothe_nano.protocols.core_agent import CoreAgentProtocol

    from soothe.rails.interpreter import LoopRailInterpreter
    from soothe.sloop.clarification.protocol import ClarificationPolicy
    from soothe.sloop.relay.relay import LoopRelay
    from soothe.sloop.strange_loop import StrangeLoop
    from soothe.utils.observability.langfuse import GoalLoopTrace

logger = logging.getLogger(__name__)

# Interaction modes — single source for the submission writer (enter_loop graph
# channel + `ctx.interaction_mode`), every read-only guard, and the runner's
# CLI mirror (previously raw spellings at 4+ sites across modules).
INTERACTION_MODE_PLAN: Final = "plan"
INTERACTION_MODE_ASK: Final = "ask"
INTERACTION_MODE_AGENT: Final = "agent"
READONLY_INTERACTION_MODES: frozenset[str] = frozenset(
    {INTERACTION_MODE_PLAN, INTERACTION_MODE_ASK}
)
# The bypass execution mode (graph selection spellings import this instead
# of raw "bypass" strings).
INTERACTION_MODE_BYPASS: Final = "bypass"


@dataclass
class LoopPhaseScratch:
    """Mutable loop outputs for one iteration cycle."""

    plan_result: PlanResult | None = None
    decision: AgentDecision | None = None
    iteration_perf_start: float | None = None
    step_results: list[Any] = field(default_factory=list)
    # Plan-mode review scratch (per-iteration draft before approval).
    plan_draft_path: str | None = None
    plan_draft_markdown: str | None = None
    plan_review_comments: str | None = None
    # RFC-904: proposals from the just-finished THREAD wave.
    decompose_proposals: list[Any] = field(default_factory=list)
    # Unified goal follow-on (plan-mode approve producer today). Set by
    # ``handle_plan_mode_review_answer`` on approve; the finalize node attaches
    # it to the ``completed`` event so the daemon runs its single follow-on
    # enqueue branch (mode-agnostic, guard-owned).
    follow_on: FollowOn | None = None
    # Plan-mode reject: terminate the goal with no completion synthesis and no
    # user-facing report. Set by ``handle_plan_mode_review_answer`` on reject.
    plan_rejected: bool = False


@dataclass
class LoopRuntimeContext:
    """Shared handles for one goal run; not serialized by LangGraph."""

    strange_loop: StrangeLoop
    state_manager: StrangeLoopStateManager
    plan_manager: Any  # StepPlanManagerAdapter (duck-typed)
    checkpoint: StrangeLoopCheckpoint
    goal_record: GoalIndexEntry | None
    continue_loop_mode: bool
    recovery_valid_resume: bool
    loop_state: LoopState
    emit: Callable[[str, Any], Awaitable[None]]
    preferred_subagent: str | None = None
    interaction_mode: str | None = None
    scratch: LoopPhaseScratch = field(default_factory=LoopPhaseScratch)
    clarification_policy: ClarificationPolicy | None = None
    # IG-775: LoopRelay bridge between StrangeLoop and CoreAgent graphs. Owns
    # the interrupt → park → resume lifecycle. Constructed per goal run in
    # ``strange_loop.py`` and hydrated from the ``relay_state`` graph channel
    # at each node entry (``relay.hydrate_from_channels``).
    relay: LoopRelay | None = None
    # Next invoke resumes await_user via Command(resume=...); cleared after consume.
    clarification_resume_text: str | None = None
    clarification_resume_answers: list[str] | None = None
    # Unified follow-on (ask-verdict producer): the parked execute-origin or
    # coverage-gate clarification answer consumed on this resume turn, stashed by
    # ``node_await_clarification`` so ``node_goal_completion`` can mint the
    # user-confirmed follow-on handoff when the goal finalizes without
    # dispatching new work after the answer. ``{"questions": [...],
    # "answers": [...]}`` or None.
    clarification_handoff_answer: dict[str, Any] | None = None
    # Expiry for the handoff stash: goal DAG step ids snapshotted at answer
    # time. DISPATCH claiming a step id outside the snapshot means the goal
    # spawned work after the answer; the stash is dropped there so a later
    # completion cannot park a follow-on for work already performed.
    clarification_handoff_answer_step_ids: frozenset[str] | None = None
    ce: Any | None = None
    ce_goal_id: str | None = None
    goal_trace: GoalLoopTrace | None = None
    tail_persistence_task: asyncio.Task[None] | None = None
    # JIU-02: fire-and-forget task for reconcile_synthesis_with_step_ledger +
    # _append_goal_completion_ledger_pair, launched after the ``completed``
    # emit so the wire event is not blocked by ledger work.
    ledger_reconciliation_task: asyncio.Task[None] | None = None
    # RFC-904: queued DecompositionProposal objects awaiting RECONCILE live on
    # `scratch.decompose_proposals` (single store — it round-trips through the
    # relay channel so a fresh node entry sees them). The executor's own queue
    # is hoisted onto scratch by the execute station; RECONCILE's executor
    # sniff only recovers proposals a fatal skipped the hoist for. There is
    # deliberately no second ctx-level container — the former shadow store was
    # never written.
    # RFC-231 LoopRail: job-scoped rail interpreter bound when an autopilot
    # goal carries a ``rail_id``. Stations read this to emit ``RailEvent``s
    # after CE mutations; the interpreter alone writes the trace. Constructed
    # in ``StrangeLoop.run_with_progress`` and bound via ``bind_job`` before
    # the loop graph runs.
    rail_interpreter: LoopRailInterpreter | None = None
    # The rail id that requested autopilot rail execution for this goal.
    # When set, ``run_with_progress`` constructs the interpreter and binds
    # the job (goal id → rail) so stations can emit events.
    autopilot_rail_id: str | None = None

    @property
    def core_agent(self) -> CoreAgentProtocol:
        """CoreAgent graph (checkpoint key = `thread_id`, not loop_id)."""
        return self.strange_loop.core_agent

    async def park_for_clarification(
        self,
        pending: dict[str, Any],
        *,
        reason: str = "",
    ) -> None:
        """Park the goal for a pending clarification (CE is the source of truth).

        Writes CE ``mark_awaiting_clarification`` first, then mirrors the
        ``GoalIndexEntry.status`` derived from the CE goal via
        ``map_ce_to_index_status``. A CE failure propagates before the
        checkpoint is touched, so a half-parked goal (checkpoint parked, CE
        active) cannot exist. A checkpoint failure also propagates: CE stays
        parked as the source of truth and load-time reconciliation derives the
        checkpoint status from it, so the two stores converge. Solo / no-CE
        runs mark the checkpoint only.
        """
        logger.info(
            "[GoalLifecycle] park goal for clarification (reason=%s)",
            reason,
        )
        goal_record = self.goal_record
        iteration = int(getattr(self.loop_state, "iteration", 0))
        ce = self.ce
        goal_id = self.ce_goal_id
        mark = getattr(ce, "mark_awaiting_clarification", None) if ce is not None else None
        ce_status = STATUS_AWAITING_CLARIFICATION
        if callable(mark) and goal_id:
            # CE first: a failure here must leave the checkpoint untouched and
            # surface to the caller so it hard-defers instead of interrupting
            # on a goal the resume cannot unpark (loop 6e19).
            marked = await mark(goal_id, pending, reason=reason)
            ce_status = getattr(marked, "status", None) or STATUS_AWAITING_CLARIFICATION

        if goal_record is None:
            return
        # Derive the cache status from CE rather than hard-coding it. A failure
        # here propagates too; CE remains parked and reconciliation converges
        # the checkpoint on the next load.
        await self.state_manager.mark_goal_awaiting_clarification(
            goal_record,
            iteration=iteration,
            status=map_ce_to_index_status(ce_status),
            reason=reason or "clarification",
        )

    async def resolve_clarification(self, answers: list[str]) -> bool:
        """Resolve a parked clarification (CE is the source of truth).

        Writes CE ``answer_clarification`` first, derives the checkpoint status
        from the CE goal via ``map_ce_to_index_status``, then clears the park.

        Returns:
            True when the CE goal was parked and is now resolved (caller should
            emit ``goal_unblocked``). False when there is no CE park to resolve
            (interactive first-shot path or already-resolved resume).
        """
        ce = self.ce
        goal_id = self.ce_goal_id
        unblocked = False
        # Clear the derived cache to a live status on every answered request —
        # the original park hygiene (bf99): a stale `awaiting_clarification`
        # would false-positive the completion gate. Derive from the CE outcome
        # via the mapper rather than hard-coding `running`.
        index_status = map_ce_to_index_status("pending")
        if ce is not None and goal_id:
            get_goal = getattr(ce, "get_goal", None)
            answer_fn = getattr(ce, "answer_clarification", None)
            if callable(get_goal) and callable(answer_fn):
                try:
                    goal = await get_goal(goal_id)
                except Exception:
                    logger.exception(
                        "[GoalLifecycle] CE get_goal failed for goal %s",
                        goal_id,
                    )
                else:
                    if (
                        goal is not None
                        and getattr(goal, "status", None) == STATUS_AWAITING_CLARIFICATION
                    ):
                        try:
                            answered = await answer_fn(goal_id, list(answers))
                            unblocked = True
                            ce_status = getattr(answered, "status", None) or "pending"
                            index_status = map_ce_to_index_status(ce_status)
                        except Exception:
                            logger.exception(
                                "[GoalLifecycle] CE answer_clarification failed for goal %s",
                                goal_id,
                            )
        goal_record = self.goal_record
        if goal_record is not None:
            try:
                await self.state_manager.mark_goal_clarification_resolved(
                    goal_record, status=index_status
                )
            except Exception:
                logger.warning(
                    "[GoalLifecycle] checkpoint mark_goal_clarification_resolved failed",
                    exc_info=True,
                )
        return unblocked
