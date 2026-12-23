"""Main StrangeLoop orchestration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from soothe_nano.utils.text_preview import log_preview

from soothe.config.constants import DEFAULT_MAX_ITERATIONS
from soothe.runner.cancel_cause import classify_cancellation
from soothe.sloop.orchestrator.runtime_context import (
    READONLY_INTERACTION_MODES,
    LoopRuntimeContext,
)
from soothe.sloop.state.schemas import (
    LoopState,
    PlanResult,
)
from soothe.sloop.state.sloop_manager import StrangeLoopStateManager
from soothe.sloop.state.status_vocabulary import (
    STATUS_AWAITING_CLARIFICATION,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_IDLE,
    STATUS_INTERRUPTED,
    STATUS_RUNNING,
)
from soothe.sloop.state.working_memory import LoopWorkingMemory
from soothe.sloop.utils.continue_keyword import is_continue_keyword
from soothe.sloop.utils.goal_text import resolve_submission_line
from soothe.sloop.utils.reflection import _default_agent_decision
from soothe.sloop.utils.structural_continuation import (
    has_parked_goal_record,
    has_resumable_interrupted_goal,
    is_loop_control_signal,
)
from soothe.utils.observability.langfuse import SootheLangfuse

logger = logging.getLogger(__name__)


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from soothe_nano.protocols.core_agent import CoreAgentProtocol

    from soothe.config import SootheConfig
    from soothe.sloop.relay.relay import LoopRelay
    from soothe.sloop.state.checkpoint import StrangeLoopCheckpoint


def _hydrate_previous_plan_from_ce(state: LoopState, ce_goal: Any) -> None:
    """Restore `LoopState.previous_plan` from a reused CE goal when present.

    Without this, interrupt resume plans as if no prior wave existed even though
    the CE step DAG still holds completed steps.
    """
    raw = getattr(ce_goal, "previous_plan", None)
    if not raw or state.previous_plan is not None:
        return
    try:
        if isinstance(raw, PlanResult):
            state.previous_plan = raw
        elif isinstance(raw, dict):
            state.previous_plan = PlanResult.model_validate(raw)
    except Exception:
        logger.debug(
            "[Goal] previous_plan hydrate failed for CE goal %s",
            getattr(ce_goal, "id", None),
            exc_info=True,
        )


def _reconcile_goal_index_from_ce(
    checkpoint: StrangeLoopCheckpoint | None,
    ce_instance: Any,
) -> int:
    """Reconcile ``GoalIndexEntry.status`` from CE ``GoalNode.status``.

    RFC-SDK-003 §6: CE is the sole source of truth for goal lifecycle status.
    The checkpoint index status is a derived read-through cache. This runs
    after CE load so drift from a worker crash (where one system was written
    but not the other) is corrected on the next load.

    Only in-flight goals are reconciled — terminal statuses are stable and
    don't drift. Returns the number of corrected entries so the caller can
    persist the checkpoint when the derived cache changed.
    """
    if checkpoint is None:
        return 0
    from soothe.sloop.state.status_vocabulary import (
        is_goal_index_in_flight,
        map_ce_to_index_status,
    )

    ce_goals = {g.id: g for g in ce_instance.get_all_goals()} if ce_instance else {}
    reconciled = 0
    for entry in checkpoint.goal_history:
        if (
            not is_goal_index_in_flight(entry.status)
            and entry.status != STATUS_AWAITING_CLARIFICATION
        ):
            continue
        ce_goal = ce_goals.get(entry.goal_id)
        if ce_goal is None:
            continue
        ce_status = getattr(ce_goal, "status", None)
        if ce_status is None:
            continue
        mapped = map_ce_to_index_status(ce_status)
        if mapped != entry.status:
            logger.debug(
                "[GoalLifecycle] reconcile goal_index %s: %s -> %s (CE=%s)",
                entry.goal_id[:16],
                entry.status,
                mapped,
                ce_status,
            )
            entry.status = mapped  # type: ignore[assignment]
            reconciled += 1
    if reconciled:
        logger.info(
            "[GoalLifecycle] reconciled %d goal index entr(y/ies) from CE",
            reconciled,
        )
    return reconciled


async def _latest_prior_goal_description(ce_instance: Any, *, loop_id: str) -> str:
    """Seed text for a fallback CE goal creation: the loop's prior goal text.

    Used only when the planning/execution goal is empty and no
    CE goal is resumable (orphaned clarification answer). Picks the most
    recently updated goal assigned to this loop with a non-empty description.
    Best-effort: any failure returns "".
    """
    try:
        goals = await ce_instance.list_goals()
    except Exception:
        logger.debug("[Goal] list_goals for seed fallback failed", exc_info=True)
        return ""
    candidates = [
        goal
        for goal in goals
        if getattr(goal, "assigned_loop_id", None) == loop_id
        and str(getattr(goal, "description", "") or "").strip()
    ]
    if not candidates:
        return ""
    candidates.sort(
        key=lambda goal: str(getattr(goal, "updated_at", "") or ""),
        reverse=True,
    )
    return str(candidates[0].description).strip()


@dataclass(frozen=True, slots=True)
class _GoalSubmission:
    """The slash-skill normalization segment's outputs (one object, not six locals)."""

    execution_goal: str
    goal_user_submission: str | None
    skill_context: str | None
    slash_invoked_skill_name: str | None
    slash_invoked_skill_body: str | None
    preferred_subagent: str | None
    routing_classification: Any | None


@dataclass(frozen=True, slots=True)
class _RecoveryOutcome:
    """The recovery segment's outputs: classified checkpoint + goal cursor."""

    checkpoint: Any
    goal_record: Any
    iteration: int
    recovery_valid_resume: bool


@dataclass(frozen=True, slots=True)
class _LoopStateAssembly:
    """The LoopState-assembly segment's outputs plus its resume decisions."""

    state: Any
    interrupt_resume_in_place: bool
    force_continue_loop: bool
    continue_loop_mode: bool


@dataclass(frozen=True, slots=True)
class _CeBinding:
    """The CE-lifecycle segment's outputs: engine, goal, plan manager, backend."""

    ce_instance: Any
    ce_goal: Any
    plan_manager: Any
    persistence_backend: str


class StrangeLoop:
    """Agentic goal execution via the DISPATCH / THREAD graph.

    Orchestration is a compiled LangGraph whose configurable checkpoint key is `loop_id`.
    Execute runs claimed CE steps via CoreAgent (`thread_id`).

    Attributes:
        core_agent: CoreAgent for step execution
        config: Soothe configuration
    """

    def __init__(
        self,
        core_agent: CoreAgentProtocol,
        config: SootheConfig,
    ) -> None:
        """Initialize StrangeLoop.

        Args:
            core_agent: CoreAgent runtime
            config: Soothe configuration
        """
        self.core_agent = core_agent
        self.config = config

        # RFC-624 Phase 4: Loop-scoped CE instance (created on first run_with_progress)
        self._ce: Any | None = None

        # Hot-swap target: the live LoopRuntimeContext, set inside
        # `run_with_progress` so external callers (daemon RPC) can reach in
        # and swap the clarification policy mid-goal without waiting for the
        # next turn.
        self._live_runtime_ctx: Any | None = None

        # Eagerly resolve the fast model for scenario classification / step briefs.
        # IG-845: role fallback is owned by the model factory (`role → default`);
        # an unset `router.fast` still resolves `router.default`, so never gate
        # construction on `config.router.fast`.
        self._fast_llm: Any | None = None
        try:
            self._fast_llm = config.create_chat_model("fast")
        except Exception:
            logger.warning(
                "[StrangeLoop] failed to construct fast model; fast-path "
                "assessments will be marked unavailable",
                exc_info=True,
            )

        self._goal_synthesis_llm: Any | None = None
        try:
            self._goal_synthesis_llm = config.create_chat_model(
                config.agent.loop.goal_synthesis_model_role
            )
        except Exception:
            logger.warning(
                "[StrangeLoop] failed to construct goal-synthesis model role=%s; "
                "falling back to fast model",
                config.agent.loop.goal_synthesis_model_role,
                exc_info=True,
            )
            self._goal_synthesis_llm = self._fast_llm

    def goal_synthesis_model(self) -> Any:
        """Resolved chat model for goal-completion synthesis."""
        if self._goal_synthesis_llm is not None:
            return self._goal_synthesis_llm
        return self._fast_llm

    @staticmethod
    def _build_relay(
        loop_id: str,
        emit: Any,
        goal_id: str | None = None,
    ) -> LoopRelay:
        """Construct the LoopRelay bridge for one goal run.

        The relay owns the interrupt → park → resume lifecycle between the
        StrangeLoop graph and the CoreAgent graph. Hydrated from the
        `relay_state` graph channel at each node entry via
        `relay.hydrate_from_channels`. ``goal_id`` tags projections from the
        start so the first park of the goal run is goal-tagged (hydration
        alone cannot provide the id before ``relay_state`` exists).
        """
        from soothe.sloop.relay.relay import LoopRelay

        return LoopRelay(loop_id=loop_id, emit=emit, goal_id=goal_id)

    async def _auto_pick_rail(
        self,
        *,
        goal_text: str,
        workspace: str | None = None,
    ) -> str | None:
        """Auto-pick a LoopRail for an autopilot goal without an explicit rail.

        Called when `autopilot_rail_id == "auto"` (user typed
        `/autopilot <goal>` without a rail prefix). Delegates to
        `resolve_rail_for_job` which tries: explicit → workspace
        `.rail-default` → LLM-based catalog matching → config default.
        Returns `None` when the picker abstains.

        Args:
            goal_text: The goal description for LLM matching.
            workspace: Optional workspace path for catalog tier resolution.

        Returns:
            A rail id string, or `None` when auto-pick abstains.
        """
        try:
            from soothe.rails.selector import RailAutoPicker, resolve_rail_for_job

            rail_cfg = getattr(self.config.agent, "rail", None)
            default_rail = getattr(rail_cfg, "default_rail", None)
            auto_pick_enabled = getattr(rail_cfg, "rail_auto_pick", True)
            min_confidence = getattr(rail_cfg, "rail_auto_pick_min_confidence", 0.6)
            deny = getattr(rail_cfg, "rail_auto_pick_deny", [])
            max_candidates = getattr(rail_cfg, "rail_auto_pick_max_candidates", 32)
            timeout_s = getattr(rail_cfg, "rail_auto_pick_timeout_s", 120.0)
            skip_ws_default = getattr(rail_cfg, "rail_auto_pick_skip_if_workspace_default", False)
            abstain_overrides = getattr(rail_cfg, "rail_auto_pick_abstain_overrides_defaults", True)

            # Construct an LLM picker when auto_pick is enabled. The picker
            # uses the configured model role (default: think) to run a
            # structured catalog match. When the model can't be created
            # (missing API key, etc.), fall back to deterministic resolution.
            picker: RailAutoPicker | None = None
            if auto_pick_enabled:
                try:
                    from soothe_nano.llm.factory import LLMFactory

                    factory = LLMFactory(self.config)
                    model_role = getattr(rail_cfg, "rail_auto_pick_model_role", None)
                    # ModelRole is a Literal[str]; normalize enum → str.
                    role_str = str(model_role) if model_role else "think"
                    model = factory.create_chat_model(role=role_str)
                    picker = RailAutoPicker(model, soothe_config=self.config)
                except Exception:
                    logger.warning(
                        "[StrangeLoop] Failed to construct rail auto-pick model; "
                        "falling back to deterministic resolution",
                        exc_info=True,
                    )

            result = await resolve_rail_for_job(
                explicit=None,
                description=goal_text,
                workspace=workspace,
                default_rail=default_rail,
                auto_pick=auto_pick_enabled,
                min_confidence=min_confidence,
                deny=deny or None,
                max_candidates=max_candidates,
                timeout_s=timeout_s,
                skip_llm_if_workspace_default=skip_ws_default,
                abstain_overrides_defaults=abstain_overrides,
                picker=picker,
                soothe_config=self.config,
            )
            return result.rail_id
        except Exception:
            logger.warning(
                "[StrangeLoop] Rail auto-pick failed; proceeding without rail",
                exc_info=True,
            )
            return None

    def set_clarification_mode(
        self,
        mode: str,
        *,
        interaction_mode: str | None = None,
    ) -> bool:
        """Hot-swap the clarification policy on the live runtime context.

        Rebuilds the policy and atomically swaps `ctx.clarification_policy`
        and `ctx.interaction_mode`; the next `await_clarification` entry uses
        the new mode. Swaps only the policy — `SootheRunner.set_clarification_mode`
        swaps the live CoreAgent graph and then calls this.

        Args:
            mode: `"auto"` or `"manual"`.
            interaction_mode: `"bypass"` or `None` (default graph); recorded
                on the context — the `AutoModeMiddleware` gate reads
                bypass per step from the graph configurable.

        Returns:
            `True` when swapped on a live context, `False` when no goal is
            running or the goal is read-only.
        """
        ctx = self._live_runtime_ctx
        if ctx is None:
            return False
        # RFC-LOOP-031 D5: a read-only goal keeps its mode. Hot-swapping the
        # context to an agent sub-mode would desync the context from the
        # goal's channel mode and drop the read-only protection.
        if ctx.interaction_mode in READONLY_INTERACTION_MODES:
            logger.info(
                "[StrangeLoop] set_clarification_mode refused: goal is %s (read-only)",
                ctx.interaction_mode,
            )
            return False
        from soothe.sloop.clarification.runtime_factory import (
            build_clarification_policy_for_runner,
        )

        try:
            new_policy = build_clarification_policy_for_runner(
                self.config,
                mode=mode,
                emit=ctx.emit,
                human_attached=True,
                # `_active_thread_id` is set for the duration of a live goal
                # run (run_with_progress) — previously read a `_thread_id`
                # attribute that never existed, silently binding the rebuilt
                # policy to an empty thread id.
                thread_id=str(getattr(ctx.strange_loop, "_active_thread_id", "") or ""),
                loop_id=str(getattr(ctx.state_manager, "loop_id", "") or ""),
            )
        except Exception:
            logger.exception(
                "[StrangeLoop] set_clarification_mode: failed to build policy; "
                "keeping existing policy"
            )
            return False
        ctx.clarification_policy = new_policy
        ctx.interaction_mode = interaction_mode
        logger.info(
            "[StrangeLoop] clarification mode hot-swapped to %s (interaction_mode=%s)",
            mode,
            interaction_mode,
        )
        return True

    async def run(
        self,
        goal: str,
        thread_id: str,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
    ) -> PlanResult:
        """Run Plan → Execute loop for goal execution.

        Args:
            goal: Goal description to execute
            thread_id: Thread context for execution
            max_iterations: Maximum loop iterations (default: 8)

        Returns:
            PlanResult with final status and evidence
        """
        final_result = None
        async for event_type, event_data in self.run_with_progress(
            goal, thread_id, max_iterations=max_iterations
        ):
            if event_type == "completed":
                final_result = event_data["result"] if isinstance(event_data, dict) else event_data
        return final_result or PlanResult(
            status="replan",
            plan_action="new",
            decision=_default_agent_decision(goal),
            evidence_summary="",
            goal_progress="none",  #
            next_action="I need to stop here before completion.",
        )

    def _parse_goal_submission(
        self,
        goal: str,
        *,
        workspace: str | None,
        preferred_subagent: str | None,
        routing_classification: Any | None,
        clarification_answer: bool,
    ) -> _GoalSubmission:
        """Segment 1 of `run_with_progress`: parse and normalize the goal line.

        Expands a `/skill` submission (targeted mirror sync, skill context,
        execution-goal rewrite) and drops specialist routing hints a skill
        submission owns. A clarification-answer turn carries no goal text:
        the original goal is restored from CE later (segment 4).
        """
        from soothe_nano.skills.catalog import SkillCatalog, SlashSkillLine
        from soothe_nano.skills.workspace_sync import WorkspaceSkillMirror
        from soothe_nano.workspace.workspace_paths import WorkspacePaths

        goal_user_submission: str | None = None
        skill_context: str | None = None
        slash_invoked_skill_name: str | None = None
        slash_invoked_skill_body: str | None = None
        # Clarification answers are resume payloads only — never the turn goal
        # text. The original planning goal is restored from CE after load.
        execution_goal = "" if clarification_answer else goal

        # Targeted skill sync - only sync the addressed skill
        parsed_skill = None if clarification_answer else SlashSkillLine.parse(goal)
        if workspace and WorkspacePaths.from_config(self.config).virtual_mode:
            if parsed_skill is not None:
                skill_name = parsed_skill[0]
                WorkspaceSkillMirror(self.config, workspace).sync_specific(skill_name)
            # If no skill addressed, skip sync (skills are synced on-demand via middleware)

        skill_env = (
            None
            if clarification_answer
            else SkillCatalog(
                self.config,
                workspace=str(workspace) if workspace else None,
            ).try_expand_slash_line(goal)
        )
        if skill_env is not None:
            goal_user_submission = goal
            skill_context = skill_env.skill_context or None
            # state.goal carries only user instruction; body goes via <SKILL_REFERENCE>
            user_args = parsed_skill[1] if parsed_skill else ""
            execution_goal = (
                user_args.strip()
                if user_args.strip()
                else f"Execute skill: {parsed_skill[0] if parsed_skill else 'unknown'}"
            )
            slash_invoked_skill_name = parsed_skill[0] if parsed_skill else None
            slash_invoked_skill_body = skill_env.skill_context
        elif parsed_skill is not None:
            logger.warning(
                "[StrangeLoop] /skill: user line did not expand (missing skill on this host "
                "or unreadable SKILL.md); CoreAgent will see the raw line: %s",
                log_preview(goal, 120),
            )

        # A `/skill:` submission owns execution: the skill body drives CoreAgent,
        # so drop any specialist routing hint before it reaches loop state,
        # routing, or the runtime context.
        if parsed_skill is not None and (preferred_subagent or routing_classification):
            logger.info(
                "[Intent] Slash skill submitted; ignoring specialist routing hint (%s)",
                preferred_subagent,
            )
            preferred_subagent = None
            routing_classification = None

        return _GoalSubmission(
            execution_goal=execution_goal,
            goal_user_submission=goal_user_submission,
            skill_context=skill_context,
            slash_invoked_skill_name=slash_invoked_skill_name,
            slash_invoked_skill_body=slash_invoked_skill_body,
            preferred_subagent=preferred_subagent,
            routing_classification=routing_classification,
        )

    async def _recover_goal_run(
        self,
        state_manager: StrangeLoopStateManager,
        main_thread_id: str,
        execution_goal: str,
        *,
        goal: str,
        goal_user_submission: str | None,
        max_iterations: int,
        resume_interrupted: bool,
        clarification_answer: bool,
    ) -> _RecoveryOutcome:
        """Segment 2 of `run_with_progress`: the checkpoint recovery state machine.

        Loads the loop checkpoint and classifies the turn into one of:
        in-place recovery (running), interrupted-goal resume (idle),
        clarification-answer parked-goal reuse, or a fresh goal. Mutates
        nothing outside the state manager.
        """
        checkpoint: Any = None
        goal_record: Any = None
        iteration = 0
        recovery_valid_resume = False
        checkpoint = await state_manager.load()

        # Try to recover from checkpoint (RFC-216: loop-scoped).

        if checkpoint is not None:
            checkpoint_normalized = False
            if checkpoint.current_thread_id != main_thread_id:
                checkpoint.current_thread_id = main_thread_id
                checkpoint_normalized = True
            if checkpoint_normalized:
                await state_manager.save(checkpoint)
                logger.info(
                    "Normalized checkpoint thread identity to loop_id: loop=%s current_thread_id=%s",
                    state_manager.loop_id,
                    main_thread_id,
                )
        # valid resume of a running checkpoint (structural plan-bootstrap guard)
        recovery_valid_resume = False
        goal_record = None
        iteration = 0

        if checkpoint and checkpoint.status == STATUS_RUNNING:
            current_goal_index = checkpoint.current_goal_index
            if 0 <= current_goal_index < len(checkpoint.goal_history):
                goal_record = checkpoint.goal_history[current_goal_index]
                exec_cp = checkpoint.execution_checkpoint or {}
                iteration = int(exec_cp.get("iteration") or 0)
                recovery_valid_resume = True
                logger.info(
                    "Recovering from checkpoint at iteration %d (goal: %s)",
                    iteration,
                    goal_record.goal_id,
                )
            elif checkpoint.goal_history and any(
                g.status in (STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED)
                for g in checkpoint.goal_history
            ):
                # RFC-225: daemon's pre-query metadata write can clobber `status`
                # from "idle" back to "running" while `current_goal_index` stays
                # at -1 (left by finalize_goal). Goal history still holds prior
                # completed goals — treat as idle continuation: append a new goal,
                # seed from prior, preserve history.
                logger.info(
                    "Checkpoint status=running but current_goal_index=%d with %d prior goal(s); "
                    "treating as idle continuation (loop=%s)",
                    current_goal_index,
                    len(checkpoint.goal_history),
                    state_manager.loop_id,
                )
                # Restore the logical "idle" status before calling start_new_goal
                # (which refuses to start a goal when status=="running").
                checkpoint.status = STATUS_IDLE
                checkpoint.current_thread_id = main_thread_id
                goal_record = state_manager.start_new_goal(execution_goal, max_iterations)
                # RFC-624 Phase 4 Step 3: seeding removed — CE ledger spans all goals
                await state_manager.begin_goal(checkpoint, goal_record)
                iteration = 0
                recovery_valid_resume = False
            elif not checkpoint.goal_history:
                # Running row with zero goals: nothing was ever in flight — an
                # external status write landed before `begin_goal` persisted a
                # goal. Continue as idle instead of wiping lifetime counters.
                logger.warning(
                    "Checkpoint status=running with no goal history "
                    "(goal index %d); continuing as idle (loop=%s)",
                    current_goal_index,
                    state_manager.loop_id,
                )
                checkpoint.status = STATUS_IDLE
                checkpoint.current_thread_id = main_thread_id
                goal_record = state_manager.start_new_goal(execution_goal, max_iterations)
                await state_manager.begin_goal(checkpoint, goal_record)
                iteration = 0
                recovery_valid_resume = False
            else:
                logger.warning(
                    "Checkpoint has invalid goal index %d (history length: %d), re-initializing",
                    current_goal_index,
                    len(checkpoint.goal_history),
                )
                checkpoint = await state_manager.initialize(main_thread_id, max_iterations)
                goal_record = state_manager.start_new_goal(execution_goal, max_iterations)
                await state_manager.begin_goal(checkpoint, goal_record)
                iteration = 0
                recovery_valid_resume = False

        elif checkpoint and checkpoint.status == STATUS_IDLE:
            checkpoint.current_thread_id = main_thread_id
            user_line_early = resolve_submission_line(goal_user_submission, goal)
            # After cancel, interrupt touch may leave status=idle while the
            # StrangeLoop goal index entry is still running. Resume that goal in place
            # when the user sends retry/continue/resume instead of start_new_goal("retry").
            if (
                not resume_interrupted
                and not clarification_answer
                and has_resumable_interrupted_goal(checkpoint)
                and is_loop_control_signal(user_line_early)
            ):
                goal_record = checkpoint.goal_history[checkpoint.current_goal_index]
                if goal_record.status in (STATUS_CANCELLED, STATUS_INTERRUPTED):
                    # Re-activate a cancelled (hard kill) or interrupted
                    # (user cancel via mark_goal_interrupted) goal so the
                    # loop resumes in place from the persisted iteration
                    # cursor rather than starting a fresh goal.
                    await state_manager.reactivate_goal(checkpoint, goal_record)
                exec_cp = checkpoint.execution_checkpoint or {}
                iteration = int(exec_cp.get("iteration") or 0)
                recovery_valid_resume = True
                logger.info(
                    "Resuming interrupted goal after idle touch: loop=%s goal=%s iter=%d",
                    state_manager.loop_id,
                    goal_record.goal_id,
                    iteration,
                )
            elif clarification_answer and has_parked_goal_record(checkpoint):
                # A clarification answer resumes the parked goal in place —
                # never mint a new goal record. The relay inbox entry and
                # the scratch projection are tagged with the parked goal's
                # id; a new record (…_goal_1) changes the id and the relay's
                # stale-goal filters drop the parked clarification + scratch
                # on hydration, leaving execute without a decision
                # (goal_id discontinuity across clarification resume).
                goal_record = checkpoint.goal_history[checkpoint.current_goal_index]
                await state_manager.reactivate_goal(checkpoint, goal_record)
                exec_cp = checkpoint.execution_checkpoint or {}
                iteration = int(exec_cp.get("iteration") or 0)
                recovery_valid_resume = True
                logger.info(
                    "Clarification resume reuses parked goal in place: loop=%s goal=%s iter=%d",
                    state_manager.loop_id,
                    goal_record.goal_id,
                    iteration,
                )
            else:
                goal_record = state_manager.start_new_goal(execution_goal, max_iterations)
                # RFC-624 Phase 4 Step 3: seeding removed — CE ledger spans all goals
                # via ce.load() which restores prior DAG + ledger state.
                await state_manager.begin_goal(checkpoint, goal_record)
                iteration = 0
                logger.info(
                    "continued loop %s: new goal id=%s idx=%d",
                    state_manager.loop_id,
                    goal_record.goal_id,
                    checkpoint.current_goal_index,
                )

        else:
            if checkpoint is not None:
                logger.info(
                    "Starting fresh StrangeLoop checkpoint (prior status=%s loop_id=%s)",
                    checkpoint.status,
                    state_manager.loop_id,
                )
            checkpoint = await state_manager.initialize(main_thread_id, max_iterations)
            goal_record = state_manager.start_new_goal(execution_goal, max_iterations)

            logger.debug(
                "created goal: id=%s idx=%d obj=%d",
                goal_record.goal_id,
                len(checkpoint.goal_history),
                id(goal_record),
            )

            await state_manager.begin_goal(checkpoint, goal_record)
        return _RecoveryOutcome(
            checkpoint=checkpoint,
            goal_record=goal_record,
            iteration=iteration,
            recovery_valid_resume=recovery_valid_resume,
        )

    async def _assemble_loop_state(
        self,
        *,
        goal: str,
        execution_goal: str,
        goal_user_submission: str | None,
        skill_context: str | None,
        slash_invoked_skill_name: str | None,
        slash_invoked_skill_body: str | None,
        workspace: str | None,
        max_iterations: int,
        routing_classification: Any | None,
        approved_plan_path: str | None,
        resume_interrupted: bool,
        clarification_answer: bool,
        checkpoint: Any,
        goal_record: Any,
        iteration: int,
        recovery_valid_resume: bool,
        main_thread_id: str,
        state_manager: StrangeLoopStateManager,
    ) -> _LoopStateAssembly:
        """Segment 3 of `run_with_progress`: LoopState assembly.

        Decides interrupt-resume-in-place vs fresh-goal bootstrap from the
        submission line, assembles the `LoopState` (working memory, logs,
        resume-topic persistence), and derives `continue_loop_mode`.
        """
        user_submission_line = resolve_submission_line(goal_user_submission, goal)
        # Interrupt-resume keywords resume the same goal in place. Idle-loop
        # continue keywords (without recovery) still bootstrap a new goal.
        interrupt_resume_in_place = (
            (not resume_interrupted)
            and recovery_valid_resume
            and is_loop_control_signal(user_submission_line)
        )
        force_continue_loop = (
            (not resume_interrupted)
            and is_continue_keyword(user_submission_line)
            and not interrupt_resume_in_place
        )
        if interrupt_resume_in_place and goal_record is not None:
            if goal_record.status == STATUS_CANCELLED:
                if checkpoint is not None:
                    await state_manager.reactivate_goal(checkpoint, goal_record)
            logger.info(
                "[Goal] interrupt resume in place (goal=%s iter=%d signal=%s)",
                goal_record.goal_id,
                iteration,
                log_preview(user_submission_line, 40),
            )

        # RFC-225: continue_loop when prior goal(s) exist beside the active one.
        continue_loop_mode = len(checkpoint.goal_history) >= 2

        state = LoopState(
            goal=execution_goal,
            goal_user_submission=goal_user_submission,
            skill_context=skill_context,
            slash_invoked_skill_name=slash_invoked_skill_name,
            slash_invoked_skill_body=slash_invoked_skill_body,
            thread_id=main_thread_id,
            workspace=workspace,
            iteration=iteration,  # Use recovered or initial iteration
            max_iterations=max_iterations,
            routing_classification=routing_classification,
            loop_messages=[],  # RFC-624 Phase 4 Stage 2: CE ledger spans all goals
            approved_plan_path=approved_plan_path,
        )

        # RFC-225: propagate continue_loop_mode onto LoopState for executor wiring
        state.continue_loop = continue_loop_mode

        wm_cfg = self.config.agent.loop.working_memory
        if wm_cfg.enabled:
            state.working_memory = LoopWorkingMemory(
                thread_id=main_thread_id,
                max_inline_chars=wm_cfg.max_inline_chars,
                max_entry_chars_before_spill=wm_cfg.max_entry_chars_before_spill,
            )

        if clarification_answer:
            logger.info(
                "[Goal] clarification resume (max_iterations=%d, iteration=%d, "
                "continue_loop=%s); restoring original goal from CE",
                max_iterations,
                state.iteration,
                continue_loop_mode,
            )
        else:
            logger.info(
                "[Goal] %s (max_iterations=%d, iteration=%d, continue_loop=%s)",
                log_preview(execution_goal, 80),
                max_iterations,
                state.iteration,
                continue_loop_mode,
            )

        from soothe.sloop.state.resume_topic import schedule_resume_topic_persistence
        from soothe.sloop.utils.goal_text import resolve_user_request

        if not clarification_answer:
            schedule_resume_topic_persistence(
                config=self.config,
                loop_id=state_manager.loop_id,
                goal_text=resolve_user_request(state),
                is_first_loop_goal=checkpoint.total_goals_completed == 0,
            )

        return _LoopStateAssembly(
            state=state,
            interrupt_resume_in_place=interrupt_resume_in_place,
            force_continue_loop=force_continue_loop,
            continue_loop_mode=continue_loop_mode,
        )

    async def _ensure_context_engine(
        self,
        *,
        state: Any,
        emit: Any,
        checkpoint: Any,
        state_manager: StrangeLoopStateManager,
        execution_goal: str,
        clarification_answer: bool,
        clarification_answers: list[str] | None,
        force_continue_loop: bool,
        interrupt_resume_in_place: bool,
        recovery_valid_resume: bool,
        resume_interrupted: bool,
        max_iterations: int,
    ) -> _CeBinding:
        """Segment 4 of `run_with_progress`: CE lifecycle + goal restore-or-create.

        Loads (or reuses) the loop-scoped ContextEngine, reconciles the goal
        index, restores the CE goal for clarification/interrupt resumes, or
        creates one from the planning goal — then binds CE to the LoopState
        and wraps the step plan manager. The pre-graph CE save and the
        "ContextEngine active" log close the segment.
        """
        plan_manager: Any

        plan_manager: Any

        # RFC-624 Phase 4: ContextEngine is always active
        from soothe.context import StepPlanManagerAdapter
        from soothe.context.engine import ContextEngine as _ContextEngine
        from soothe.context.store_factory import (
            resolve_context_engine_persistence,
        )

        persistence_backend = self.config.persistence.default_backend

        persistence = resolve_context_engine_persistence(
            self.config,
            state_manager.loop_id,
        )

        # RFC-624 Phase 4: Loop-scoped CE lifecycle. Create once per
        # loop_id, persist across goals. On subsequent calls, reuse the
        # existing instance, load prior DAG, and add a new goal.
        if self._ce is None:
            self._ce = _ContextEngine(persistence=persistence)

        exec_ledger_cfg = self.config.agent.loop.execute_prompt_ledger
        self._ce.execute_ai_ledger_max_tokens = exec_ledger_cfg.execute_ai_ledger_max_tokens
        self._ce.ledger.max_archived_entries = self.config.agent.loop.ledger_max_archived_entries

        ce_instance = self._ce

        loaded = await ce_instance.load()

        if isinstance(loaded, Exception):
            logger.warning("[CE] load() failed: %s", loaded, exc_info=True)
            loaded = False
        if loaded:
            logger.info(
                "ContextEngine loaded prior state (goals=%d, backend=%s)",
                len(ce_instance.get_all_goals()),
                persistence_backend,
            )
            # RFC-SDK-003 §6: reconcile checkpoint goal index status from
            # CE as the sole source of truth. CE GoalNode.status is
            # authoritative; GoalIndexEntry.status is a derived cache.
            # Persist the corrected cache so a consumer reading the
            # checkpoint directly (history/recovery) sees the same value.
            if _reconcile_goal_index_from_ce(checkpoint, ce_instance):
                await state_manager.save(checkpoint, include_goal_history=True)

        if force_continue_loop and loaded:
            for prior in ce_instance.get_all_goals():
                if prior.status == "active":
                    await ce_instance.cancel_goal(prior.id, reason="continue_keyword")
            await ce_instance.save()

        from soothe.sloop.utils.goal_text import (
            apply_clarification_resume_goal_text,
            resolve_clarification_resume_ce_goal,
            resolve_interrupt_resume_ce_goal,
            resolve_planning_goal,
        )

        ce_goal: Any = None
        if clarification_answer:
            ce_goal = resolve_clarification_resume_ce_goal(
                ce_instance, loop_id=state_manager.loop_id
            )
            if ce_goal is not None:
                original = apply_clarification_resume_goal_text(state, ce_goal)
                goal_status = getattr(ce_goal, "status", None)
                if goal_status == STATUS_AWAITING_CLARIFICATION:
                    # The goal was parked for user input (plan-mode review /
                    # ask_user). Transition it back to `pending` so the
                    # graph can re-activate it via `activate_goal`. This
                    # happens when a worker crashed/restarted while the
                    # goal was parked — the CE persisted the
                    # `awaiting_clarification` status, and the
                    # clarification-resume turn must unpark it.
                    await ce_instance.answer_clarification(
                        ce_goal.id, answers=tuple(clarification_answers or [])
                    )
                    await ce_instance.activate_goal(ce_goal.id, loop_id=state_manager.loop_id)
                elif goal_status == "pending":
                    await ce_instance.activate_goal(ce_goal.id, loop_id=state_manager.loop_id)
                elif getattr(ce_goal, "assigned_loop_id", None) != state_manager.loop_id:
                    ce_goal.assigned_loop_id = state_manager.loop_id
                logger.info(
                    "[Goal] clarification resume reused CE goal %s: %s",
                    ce_goal.id,
                    log_preview(original or "(empty)", 80),
                )
                # Surface the restored original goal so the runner
                # retitles step cards with it instead of the answer text
                # that drove this turn's input. Internal display event —
                # the runner consumes it and never forwards it.
                if (original or "").strip():
                    await emit("goal_restored", {"goal": original.strip()})
            else:
                logger.warning(
                    "[Goal] clarification resume found no active CE goal for loop=%s; "
                    "creating a new CE goal from restored state",
                    state_manager.loop_id,
                )

        # resume interrupted work on the same CE goal + step DAG.
        if ce_goal is None and (
            interrupt_resume_in_place or (recovery_valid_resume and resume_interrupted)
        ):
            ce_goal = resolve_interrupt_resume_ce_goal(ce_instance, loop_id=state_manager.loop_id)
            if ce_goal is not None:
                try:
                    await ce_instance.resume_interrupted_goal(
                        ce_goal.id, loop_id=state_manager.loop_id
                    )
                except Exception:
                    logger.warning(
                        "[Goal] CE resume_interrupted_goal failed for %s; falling back",
                        getattr(ce_goal, "id", None),
                        exc_info=True,
                    )
                    ce_goal = None
                else:
                    original = apply_clarification_resume_goal_text(state, ce_goal)
                    _hydrate_previous_plan_from_ce(state, ce_goal)
                    logger.info(
                        "[Goal] interrupt resume reused CE goal %s: %s",
                        ce_goal.id,
                        log_preview(original or "(empty)", 80),
                    )

        if ce_goal is None:
            # IG-812 seed invariant: never create a CE goal with an
            # empty description. A clarification-answer turn deliberately
            # carries no goal text (`execution_goal = ""` above) and the
            # CE restore may find no resumable goal (bf99: the origin
            # goal completed underneath the pending ask) — in that case
            # seed from the loop's most recent prior goal so downstream
            # consumers (decompose / executor / veritas) still see the
            # original request instead of an empty one.
            ce_description = resolve_planning_goal(state) or execution_goal
            if not ce_description:
                ce_description = await _latest_prior_goal_description(
                    ce_instance, loop_id=state_manager.loop_id
                )
                if ce_description:
                    logger.info(
                        "[Goal] seeded CE goal description from the loop's prior goal (loop=%s)",
                        state_manager.loop_id,
                    )
            if not ce_description:
                logger.error(
                    "[Goal] creating CE goal with empty description (loop=%s): no "
                    "planning goal, execution goal, or restorable prior goal — "
                    "downstream consumers will see an empty original request",
                    state_manager.loop_id,
                )
            ce_goal = await ce_instance.create_goal(
                ce_description,
                generating_reasoning="StrangeLoop goal",
                source="user",
                max_iterations=max_iterations,
            )
            await ce_instance.activate_goal(ce_goal.id, loop_id=state_manager.loop_id)

        # Persist CE before the graph can park on `await_user` (plan review
        # / ask_user). Without this, clarification resume loads an
        # empty DAG and fabricates a blank CE goal.
        try:
            await ce_instance.save()
        except Exception:
            logger.warning(
                "[CE] save after goal activate failed (loop=%s goal=%s)",
                state_manager.loop_id,
                getattr(ce_goal, "id", None),
                exc_info=True,
            )

        # RFC-624 Phase 4 Step 3: bind CE to LoopState
        state.bind_ce(ce_instance, ce_goal.id)

        plan_manager = StepPlanManagerAdapter(
            subengine=ce_instance.planning.step,
            goal_id=ce_goal.id,
        )

        logger.info(
            "ContextEngine active (goal_id=%s, backend=%s)",
            ce_goal.id,
            persistence_backend,
        )

        return _CeBinding(
            ce_instance=ce_instance,
            ce_goal=ce_goal,
            plan_manager=plan_manager,
            persistence_backend=persistence_backend,
        )

    async def run_with_progress(
        self,
        goal: str,
        thread_id: str,
        workspace: str | None = None,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        loop_id: str | None = None,  # explicit loop_id parameter
        routing_classification: Any | None = None,  # RoutingClassification
        preferred_subagent: str | None = None,
        shared_pool: Any | None = None,  # SharedPostgreSQLPool for high-concurrency
        clarification_policy: Any | None = None,  # RFC-622: ClarificationPolicy injection
        clarification_answer: bool = False,  # RFC-622: hint that goal is a resume answer
        clarification_answers: list[str] | None = None,  # RFC-622: per-question answer list
        resume_interrupted: bool = False,  # daemon crash recovery admission
        goal_trace: Any | None = None,  # GoalLoopTrace when Langfuse enabled
        preamble: list[Any] | None = None,  # RFC-222 §Goal-Report-Pair Projection
        interaction_mode: str
        | None = None,  # per-goal "agent"|"ask"|"plan"|"bypass" graph selection
        approved_plan_path: str | None = None,  # Bug #3: plan-mode approve exec goal
        autopilot_rail_id: str
        | None = None,  # RFC-231: autopilot rail id → bind LoopRailInterpreter
    ) -> AsyncGenerator[tuple[str, Any], None]:
        """Run the goal through the StrangeLoop graph, yielding progress events.

        Args:
            goal: Goal description to execute.
            thread_id: Thread context for execution and persistence.
            workspace: Thread-specific workspace path.
            max_iterations: Maximum loop iterations.
            loop_id: Loop ID; auto-generated UUID when `None`.
            routing_classification: `RoutingClassification` for CoreAgent.
            preferred_subagent: Subagent hint for delegation.
            shared_pool: `SharedPostgreSQLPool` for high-concurrency setups.
            clarification_policy: `ClarificationPolicy` for the
                `await_clarification` node; requests deferred when `None`.
            clarification_answer: Hint that `goal` is a resume answer.
            clarification_answers: Per-question answers for multi-question
                clarifications.
            resume_interrupted: Recover an in-flight `status=running` goal.
            goal_trace: Pre-allocated `GoalLoopTrace` for Langfuse.
            preamble: Ancestor `(user, ai)` message pairs to seed the CE ledger.
            interaction_mode: CoreAgent graph selection
                (`agent`/`ask`/`plan`/`bypass`).
            approved_plan_path: Plan-mode approve exec goal path.
            autopilot_rail_id: Rail ID; binds a `LoopRailInterpreter`.

        Yields:
            `(event_type, event_data)` tuples for progress updates.
        """
        submission = self._parse_goal_submission(
            goal,
            workspace=workspace,
            preferred_subagent=preferred_subagent,
            routing_classification=routing_classification,
            clarification_answer=clarification_answer,
        )
        goal_user_submission = submission.goal_user_submission
        skill_context = submission.skill_context
        slash_invoked_skill_name = submission.slash_invoked_skill_name
        slash_invoked_skill_body = submission.slash_invoked_skill_body
        execution_goal = submission.execution_goal
        preferred_subagent = submission.preferred_subagent
        routing_classification = submission.routing_classification

        # Initialize StrangeLoop state manager (RFC-205, loop_id parameter, config)
        # Pass shared_pool for high-concurrency support
        state_manager = StrangeLoopStateManager(
            loop_id,
            config=self.config,
            shared_pool=shared_pool,
        )
        # RFC-223: Main StrangeLoop thread id must align to loop_id.
        # Keep caller-provided thread_id for upstream intent/routing context, but normalize
        # all StrangeLoop checkpoint + execution thread bookkeeping to loop_id.
        main_thread_id = state_manager.loop_id
        if thread_id and thread_id != main_thread_id:
            logger.info(
                "[StrangeLoop] normalizing main thread_id to loop_id: input=%s loop_id=%s",
                thread_id,
                main_thread_id,
            )

        # RFC-223: Main StrangeLoop thread id aligns to loop_id; persistence is
        # handled by the manager/backends (goal_records + agentloop_loops only).

        runtime_ctx: LoopRuntimeContext | None = None
        pce_monitor = None  # RFC-SLP-005 PCE monitor handle
        try:
            checkpoint: Any = None

            active_goal_trace = goal_trace
            if (
                active_goal_trace is None
                and not clarification_answer
                and self.config.observability.langfuse.enabled
            ):
                active_goal_trace = SootheLangfuse(self.config).begin_goal_loop(
                    session_id=main_thread_id,
                    loop_id=state_manager.loop_id,
                )

            recovery = await self._recover_goal_run(
                state_manager,
                main_thread_id,
                execution_goal,
                goal=goal,
                goal_user_submission=goal_user_submission,
                max_iterations=max_iterations,
                resume_interrupted=resume_interrupted,
                clarification_answer=clarification_answer,
            )
            checkpoint = recovery.checkpoint
            goal_record = recovery.goal_record
            iteration = recovery.iteration
            recovery_valid_resume = recovery.recovery_valid_resume

            assembly = await self._assemble_loop_state(
                goal=goal,
                execution_goal=execution_goal,
                goal_user_submission=goal_user_submission,
                skill_context=skill_context,
                slash_invoked_skill_name=slash_invoked_skill_name,
                slash_invoked_skill_body=slash_invoked_skill_body,
                workspace=workspace,
                max_iterations=max_iterations,
                routing_classification=routing_classification,
                approved_plan_path=approved_plan_path,
                resume_interrupted=resume_interrupted,
                clarification_answer=clarification_answer,
                checkpoint=checkpoint,
                goal_record=goal_record,
                iteration=iteration,
                recovery_valid_resume=recovery_valid_resume,
                main_thread_id=main_thread_id,
                state_manager=state_manager,
            )
            state = assembly.state
            interrupt_resume_in_place = assembly.interrupt_resume_in_place
            force_continue_loop = assembly.force_continue_loop
            continue_loop_mode = assembly.continue_loop_mode

            queue: asyncio.Queue[Any] = asyncio.Queue()
            _graph_sentinel = object()

            async def emit(event_type: str, event_data: Any) -> None:
                """Enqueue a typed event onto the stream queue."""
                await queue.put((event_type, event_data))

            from soothe.sloop.clarification.runtime_factory import (
                bind_clarification_emit,
            )

            bind_clarification_emit(clarification_policy, emit)

            ce_binding = await self._ensure_context_engine(
                state=state,
                emit=emit,
                checkpoint=checkpoint,
                state_manager=state_manager,
                execution_goal=execution_goal,
                clarification_answer=clarification_answer,
                clarification_answers=clarification_answers,
                force_continue_loop=force_continue_loop,
                interrupt_resume_in_place=interrupt_resume_in_place,
                recovery_valid_resume=recovery_valid_resume,
                resume_interrupted=resume_interrupted,
                max_iterations=max_iterations,
            )
            ce_instance = ce_binding.ce_instance
            ce_goal = ce_binding.ce_goal
            plan_manager = ce_binding.plan_manager

            # RFC-222 §Goal-Report-Pair Projection: seed ancestor (user, ai)
            # pairs into the CE ledger as a preamble transcript before the
            # graph runs. `loop_messages` is rebuilt from this ledger on
            # every access (RFC-214), so the pairs surface to the planner /
            # plan review / executor with no extra wiring. `None`/empty → existing path.
            if preamble:
                from soothe.sloop.orchestrator.stations import PHASE_PREAMBLE

                seeded = 0
                for msg in preamble:
                    try:
                        await ce_instance.record_message(msg, phase=PHASE_PREAMBLE)
                        seeded += 1
                    except Exception:
                        logger.warning(
                            "[StrangeLoop] preamble seed dropped a message (loop=%s); continuing",
                            state_manager.loop_id,
                            exc_info=True,
                        )
                if seeded:
                    logger.info(
                        "[StrangeLoop] seeded %d preamble message(s) (loop=%s, goal=%s)",
                        seeded,
                        state_manager.loop_id,
                        ce_goal.id,
                    )

            # RFC-231 LoopRail: when an autopilot goal carries a rail id,
            # construct a job-scoped `LoopRailInterpreter` and bind the job
            # (goal id → rail) before the loop graph runs. Stations read
            # `ctx.rail_interpreter` to emit `RailEvent`s after CE
            # mutations; the interpreter alone writes the trace. Bind failure
            # is non-fatal: the goal proceeds without rail instrumentation and
            # a warning is logged so a missing/malformed rail YAML never
            # blocks execution.
            #
            # When `autopilot_rail_id == "auto"`, the user typed
            # `/autopilot <goal>` without a rail prefix. Auto-pick a rail
            # via `resolve_rail_for_job` (LLM-based catalog matching) before
            # binding. If auto-pick abstains, fall back to the config default
            # rail; if that is also unset, proceed without a rail.
            rail_interpreter: Any | None = None
            effective_rail_id = autopilot_rail_id
            if autopilot_rail_id == "auto":
                effective_rail_id = await self._auto_pick_rail(
                    goal_text=goal,
                    workspace=workspace,
                )
                if effective_rail_id:
                    logger.info(
                        "[StrangeLoop] Auto-picked rail=%s for goal=%s",
                        effective_rail_id,
                        ce_goal.id,
                    )
                else:
                    logger.info(
                        "[StrangeLoop] Rail auto-pick abstained for goal=%s; "
                        "proceeding without rail instrumentation",
                        ce_goal.id,
                    )
            if effective_rail_id and effective_rail_id != "auto":
                try:
                    from soothe.rails.interpreter import LoopRailInterpreter

                    rail_interpreter = LoopRailInterpreter(
                        ce_instance,
                        soothe_config=self.config,
                    )
                    await rail_interpreter.bind_job(
                        ce_goal.id,
                        rail_id=effective_rail_id,
                    )
                    logger.info(
                        "[StrangeLoop] LoopRailInterpreter bound (goal=%s, rail=%s)",
                        ce_goal.id,
                        effective_rail_id,
                    )
                except Exception:
                    logger.warning(
                        "[StrangeLoop] LoopRailInterpreter bind failed "
                        "(goal=%s, rail=%s); proceeding without rail instrumentation",
                        ce_goal.id,
                        effective_rail_id,
                        exc_info=True,
                    )
                    rail_interpreter = None

            ctx = LoopRuntimeContext(
                strange_loop=self,
                state_manager=state_manager,
                plan_manager=plan_manager,
                checkpoint=checkpoint,
                goal_record=goal_record,
                continue_loop_mode=continue_loop_mode,
                recovery_valid_resume=recovery_valid_resume,
                loop_state=state,
                emit=emit,
                preferred_subagent=preferred_subagent,
                interaction_mode=interaction_mode,
                clarification_policy=clarification_policy,
                clarification_resume_text=goal if clarification_answer else None,
                clarification_resume_answers=(
                    list(clarification_answers)
                    if clarification_answer and clarification_answers
                    else None
                ),
                ce=ce_instance,
                ce_goal_id=ce_goal.id,
                goal_trace=active_goal_trace,
                relay=self._build_relay(
                    state_manager.loop_id,
                    emit,
                    goal_id=getattr(goal_record, "goal_id", None),
                ),
                rail_interpreter=rail_interpreter,
                autopilot_rail_id=effective_rail_id,
            )
            runtime_ctx = ctx
            self._live_runtime_ctx = ctx
            # The live goal's graph thread id — the hot-swap path
            # (`set_clarification_mode`) reads it so a rebuilt clarification
            # policy is bound to the same thread the goal runs on.
            self._active_thread_id = thread_id

            async def pump_graph() -> None:
                """Invoke the StrangeLoop graph and recover from transient DB errors."""
                try:
                    from soothe.sloop.orchestrator.runner import (
                        invoke_strange_loop_graph,
                    )

                    await invoke_strange_loop_graph(ctx)
                except Exception as e:
                    # GraphRecursionError is a per-goal safety tripwire (e.g. a
                    # routing cycle). Scope it to the current goal: mark it
                    # interrupted so `retry`/`resume` restores the cursor, then
                    # surface a goal-level error. The loop thread survives so
                    # the next goal starts fresh with a full recursion budget.
                    from langgraph.errors import GraphRecursionError

                    if isinstance(e, GraphRecursionError):
                        logger.error(
                            "[pump_graph] GraphRecursionError for loop=%s: %s. "
                            "Marking goal interrupted (per-goal recursion budget).",
                            ctx.state_manager.loop_id,
                            e,
                        )
                        if ctx.goal_record is not None:
                            try:
                                await ctx.state_manager.mark_goal_interrupted(
                                    ctx.goal_record,
                                    iteration=ctx.loop_state.iteration,
                                    reason="graph_recursion_limit",
                                )
                            except Exception:
                                logger.warning(
                                    "[pump_graph] mark_goal_interrupted failed (loop=%s)",
                                    ctx.state_manager.loop_id,
                                    exc_info=True,
                                )
                        await queue.put(
                            (
                                "fatal_error",
                                {
                                    "error": (
                                        "Graph recursion limit reached for this goal "
                                        "(per-goal budget exhausted, likely a routing "
                                        "cycle). Goal marked interrupted; retry or "
                                        "resume to continue."
                                    ),
                                },
                            )
                        )
                    else:
                        # Check if this is a recoverable DB connection error
                        from soothe.sloop.checkpoints.retry_utils import ConnectionRetry

                        if ConnectionRetry.is_recoverable_connection_error(e):
                            logger.error(
                                "[pump_graph] DB connection error after retries: %s: %s. "
                                "Emitting fatal_error event instead of crashing daemon.",
                                type(e).__name__,
                                e,
                            )
                            await queue.put(
                                (
                                    "fatal_error",
                                    {
                                        "error": f"Database connection lost: {type(e).__name__}",
                                    },
                                )
                            )
                        else:
                            logger.error(
                                "[pump_graph] Graph execution error: %s: %s",
                                type(e).__name__,
                                e,
                                exc_info=True,
                            )
                            await queue.put(
                                (
                                    "fatal_error",
                                    {"error": str(e)},
                                )
                            )
                finally:
                    await queue.put(_graph_sentinel)

            pump_task = asyncio.create_task(pump_graph())
            try:
                # RFC-SLP-005: signal-only goal-DAG coverage monitor.
                from soothe.sloop.pce.monitor import start_pce_monitor

                pce_monitor = start_pce_monitor(
                    loop_id=ctx.state_manager.loop_id,
                    context_engine=getattr(ctx, "ce", None),
                    strange_loop=self,
                    interaction_mode=interaction_mode,
                )
            except Exception:
                logger.warning(
                    "[run_with_progress] PCE monitor spawn failed (loop=%s)",
                    ctx.state_manager.loop_id,
                    exc_info=True,
                )
                pce_monitor = None
            try:
                while True:
                    item = await queue.get()
                    if item is _graph_sentinel:
                        logger.debug(
                            "[run_with_progress] Graph sentinel received, ending stream (loop=%s)",
                            ctx.state_manager.loop_id,
                        )
                        break
                    yield item
            except asyncio.CancelledError as exc:
                pump_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pump_task
                # Persist a resumable interruption cursor so `retry` / `resume`
                # restores the iteration counter instead of restarting the goal.
                # Marking is best-effort: a second cancel during the save must not
                # mask the original cancellation propagating to the caller.
                if runtime_ctx is not None and runtime_ctx.goal_record is not None:
                    try:
                        await runtime_ctx.state_manager.mark_goal_interrupted(
                            runtime_ctx.goal_record,
                            iteration=runtime_ctx.loop_state.iteration,
                            # A leaked SystemExit/KeyboardInterrupt (asyncio converts
                            # it to task cancellation) is not a user cancel — label
                            # it so the interrupt record does not lie about origin.
                            reason=classify_cancellation(exc),
                        )
                    except Exception:
                        logger.warning(
                            "[run_with_progress] mark_goal_interrupted failed (loop=%s)",
                            runtime_ctx.state_manager.loop_id,
                            exc_info=True,
                        )
                raise
            finally:
                if not pump_task.done():
                    pump_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await pump_task
                else:
                    await pump_task
                if pce_monitor is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await pce_monitor.stop()
                    pce_monitor = None

        finally:
            from soothe.sloop.stations.completion.finalize import (
                await_goal_completion_tail_persistence,
            )

            # Drain checkpoint finalize before closing pools so a background save cannot
            # restart the async flush worker and block the thread-pool worker cleanup.
            await await_goal_completion_tail_persistence(runtime_ctx)
            if pce_monitor is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await pce_monitor.stop()
                pce_monitor = None
            # Always stop async checkpoint worker even when setup fails before graph start.
            await state_manager.close()
            # Clear the hot-swap target so a stale RPC cannot reach a finished context.
            self._live_runtime_ctx = None
            self._active_thread_id = None
