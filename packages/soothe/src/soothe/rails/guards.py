"""Guard evaluation for LoopRail conditions (structured results)."""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Protocol

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from soothe.rails.builtins_exec import RailJobState
from soothe.rails.trace_store import GuardResult

logger = logging.getLogger(__name__)

_GUARD_SYSTEM_FRAGMENT = (
    (Path(__file__).resolve().parent / "guard_system.xml").read_text(encoding="utf-8").strip()
)

_UNTRUSTED_OPEN = "<untrusted_data>"
_UNTRUSTED_CLOSE = "</untrusted_data>"

# Rate-limit "WavePlan missing" warnings per job.
_WAVE_PLAN_MISSING_WARN_AT: dict[str, float] = {}
_WAVE_PLAN_MISSING_WARN_INTERVAL_S = 300.0


@dataclass(frozen=True)
class GuardContext:
    """Inputs available to a guard evaluator for one event tick."""

    job_id: str
    event: str
    goal_id: str | None
    condition_name: str | None
    condition_text: str
    goal_summary: str
    sibling_statuses: dict[str, str]
    tags_by_goal: dict[str, list[str]]
    retry_count: int = 0
    extras: dict[str, Any] | None = None


@dataclass(frozen=True)
class StructuralFacts:
    """CE structural facts for one guard evaluation (interpreter → guards).

    The single shape both consumers read: the short-circuit branches use
    attribute access; the LLM prompt renders `as_dict()` at its boundary.
    Field defaults equal the legacy `.get(key, fallback)` fallbacks so an
    absent-facts context behaves like the old empty dict. Field order is the
    prompt rendering order — do not reorder.
    """

    job_id: str = ""
    exploration_goal_ids: list[str] = field(default_factory=list)
    planning_goal_ids: list[str] = field(default_factory=list)
    architecture_goal_ids: list[str] = field(default_factory=list)
    implementation_goal_ids: list[str] = field(default_factory=list)
    integrate_goal_ids: list[str] = field(default_factory=list)
    commit_goal_ids: list[str] = field(default_factory=list)
    review_goal_ids: list[str] = field(default_factory=list)
    qa_goal_ids: list[str] = field(default_factory=list)
    feedback_goal_ids: list[str] = field(default_factory=list)
    all_exploration_terminal: bool = False
    all_architecture_terminal: bool = False
    all_implementation_terminal: bool = False
    all_implementation_completed: bool = False
    all_integrate_terminal: bool = True
    all_commit_terminal: bool = True
    all_review_terminal: bool = True
    all_qa_terminal: bool = True
    any_qa_completed: bool = False
    any_verify_completed: bool = False
    any_integrate_completed: bool = False
    feedback_inflight: bool = False
    feedback_round: int = 0
    max_feedback_rounds: int = RailJobState.max_feedback_rounds
    acceptance_met: bool = False
    below_slice_budget: bool = True
    slices_ready_unspawned: bool = False
    trigger_needs_merge: bool = False
    trigger_just_merged: bool = False
    trigger_is_merge_resolve: bool = False
    unmerged_maker_ids: list[str] = field(default_factory=list)
    resolve_inflight_blocks_all: bool = False
    fanout_enabled: bool = False
    require_plan: bool = False
    wave_plan_ready: bool = False
    retry_count: int = 0
    pending_or_active_count: int = 0
    trigger_findings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """Render in field order — the legacy prompt literal's byte shape."""
        return {f.name: getattr(self, f.name) for f in fields(self)}


class GuardEvaluator(Protocol):
    """Evaluate a rail `when` clause."""

    async def evaluate(self, ctx: GuardContext) -> GuardResult:
        """Return structured match result for `ctx`."""


@dataclass
class ScriptedGuardEvaluator:
    """FIFO scripted responses keyed by `(event, condition_name_or_text)`.

    Missing keys default to `matched=False` so tests must explicitly allow
    builtins to fire.
    """

    scripts: dict[tuple[str, str], deque[GuardResult]]

    @classmethod
    def from_mapping(
        cls,
        mapping: dict[tuple[str, str], list[dict[str, Any] | GuardResult | bool]],
    ) -> ScriptedGuardEvaluator:
        """Build from plain dicts / bools for ergonomic tests."""
        scripts: dict[tuple[str, str], deque[GuardResult]] = {}
        for key, values in mapping.items():
            queue: deque[GuardResult] = deque()
            for item in values:
                if isinstance(item, GuardResult):
                    queue.append(item)
                elif isinstance(item, bool):
                    queue.append(GuardResult(matched=item, reasoning="scripted bool"))
                else:
                    queue.append(
                        GuardResult(
                            matched=bool(item.get("matched", False)),
                            confidence=float(item.get("confidence", 1.0)),
                            reasoning=str(item.get("reasoning", "scripted")),
                        )
                    )
            scripts[key] = queue
        return cls(scripts=scripts)

    async def evaluate(self, ctx: GuardContext) -> GuardResult:
        """Return the next scripted result for the matching event/condition."""
        key_name = (ctx.event, ctx.condition_name or "")
        key_text = (ctx.event, ctx.condition_text)
        for key in (key_name, key_text):
            queue = self.scripts.get(key)
            if queue is not None and queue:
                return queue.popleft()
            if queue is not None and not queue:
                # Exhausted explicit script → no match
                return GuardResult(
                    matched=False,
                    confidence=1.0,
                    reasoning="script exhausted",
                )
        return GuardResult(
            matched=False,
            confidence=1.0,
            reasoning="no script for condition",
        )


@dataclass
class AlwaysMatchGuardEvaluator:
    """Match every non-empty condition (and bare hooks with no when)."""

    reasoning: str = "always-match test guard"

    async def evaluate(self, ctx: GuardContext) -> GuardResult:
        """Always return a matched result with confidence 1.0."""
        return GuardResult(matched=True, confidence=1.0, reasoning=self.reasoning)


def _fanout_mode(structural: StructuralFacts) -> bool:
    """True when the bound rail declared fanout (structure signal)."""
    return bool(structural.fanout_enabled) or bool(structural.require_plan)


def _plan_ok(structural: StructuralFacts) -> bool:
    """Wave-plan readiness: no plan required, or a validated plan in place.

    Single owner — the architecture_ready / slices_ready_to_spawn /
    ready_for_next_wave branches previously spelled this gate three times.
    """
    return (not structural.require_plan) or structural.wave_plan_ready


def _slices_spawn_ok(view: _ConditionView) -> bool:
    """Shared structural gate for the slice-spawn conditions."""
    structural = view.structural
    return (
        view.event in {"goal_completed", "dag_idle"}
        and structural.all_architecture_terminal
        and _plan_ok(structural)
        and structural.slices_ready_unspawned
        and structural.below_slice_budget
    )


@dataclass(frozen=True)
class _ConditionView:
    """Arguments one structural condition resolver reads."""

    name: str
    event: str
    trigger_tags: list[str]
    structural: StructuralFacts


def _resolve_architecture_ready(view: _ConditionView) -> GuardResult:
    """Initial fan-out only (no makers yet). Later growth uses
    slices_ready_to_spawn streaming.
    """
    structural = view.structural
    architecture_done = structural.all_architecture_terminal
    has_makers = bool(structural.implementation_goal_ids)
    plan_ok = _plan_ok(structural)
    if view.event == "dag_idle":
        ok = architecture_done and not has_makers and plan_ok
    else:
        ok = (
            view.event == "goal_completed"
            and "architecture" in view.trigger_tags
            and architecture_done
            and not has_makers
            and plan_ok
        )
    if (
        not ok
        and architecture_done
        and not has_makers
        and structural.require_plan
        and not (structural.wave_plan_ready)
    ):
        job_key = structural.job_id or ""
        now = time.monotonic()
        last = _WAVE_PLAN_MISSING_WARN_AT.get(job_key, 0.0)
        if job_key and (now - last) >= _WAVE_PLAN_MISSING_WARN_INTERVAL_S:
            _WAVE_PLAN_MISSING_WARN_AT[job_key] = now
            logger.warning(
                "WavePlan missing for job %s — architecture finished but "
                "no flat WavePlan applied into rail state; makers will not "
                "spawn until a valid plan is supplied via structured fields, "
                "recommended dumps, wave_plan_path, or completion JSON "
                "(restart daemon after upgrades so the architecture gate is live)",
                job_key[:8],
            )
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: architecture_done={architecture_done} "
            f"has_makers={has_makers} require_plan={structural.require_plan} "
            f"wave_plan_ready={structural.wave_plan_ready} event={view.event}"
        ),
    )


def _resolve_slices_ready_to_spawn(view: _ConditionView) -> GuardResult:
    """Streaming catalog growth — do not require idle DAG."""
    structural = view.structural
    # Catalog expansion room: spawned_slices < effective_max_slices (IG-732).
    below_slice_budget = structural.below_slice_budget
    plan_ok = _plan_ok(structural)
    ready = structural.slices_ready_unspawned
    ok = _slices_spawn_ok(view)
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: slices_ready_to_spawn ready={ready} "
            f"plan_ok={plan_ok} below_slice_budget={below_slice_budget} event={view.event}"
        ),
    )


def _resolve_maker_needs_merge(view: _ConditionView) -> GuardResult:
    structural = view.structural
    unmerged = list(structural.unmerged_maker_ids)
    resolve_done = structural.trigger_is_merge_resolve
    maker_done = (
        view.event == "goal_completed"
        and "implementation" in view.trigger_tags
        and "feedback" not in view.trigger_tags
        and "resolve" not in view.trigger_tags
        and structural.trigger_needs_merge
    )
    resolve_retry = view.event == "goal_completed" and resolve_done and bool(unmerged)
    idle_retry = (
        view.event == "dag_idle" and bool(unmerged) and not structural.resolve_inflight_blocks_all
    )
    ok = maker_done or resolve_retry or idle_retry
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: maker_needs_merge "
            f"tags={view.trigger_tags} needs={structural.trigger_needs_merge} "
            f"unmerged={len(unmerged)} resolve_done={resolve_done} "
            f"idle={view.event == 'dag_idle'}"
        ),
    )


def _resolve_maker_merged(view: _ConditionView) -> GuardResult:
    ok = (
        view.event == "goal_completed"
        and "implementation" in view.trigger_tags
        and view.structural.trigger_just_merged
    )
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning="structural short-circuit: maker_merged",
    )


def _resolve_wave_makers_done(view: _ConditionView) -> GuardResult:
    """Integrate only when every *active* wave maker completed — pruned
    retries and feedback optimize goals are excluded from the fact set.
    dag_idle recovers when makers finished but integrate never spawned.
    """
    structural = view.structural
    has_makers = bool(structural.implementation_goal_ids)
    all_makers_completed = structural.all_implementation_completed
    no_integrate_yet = not structural.integrate_goal_ids
    if view.event == "dag_idle":
        ok = all_makers_completed and has_makers and no_integrate_yet
    else:
        ok = (
            view.event == "goal_completed"
            and "implementation" in view.trigger_tags
            and all_makers_completed
            and has_makers
        )
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: all_makers_completed={all_makers_completed} "
            f"event={view.event} integrate_ids={bool(structural.integrate_goal_ids)}"
        ),
    )


def _resolve_needs_commit(view: _ConditionView) -> GuardResult:
    """After integrate, or after makers when integrate was skipped."""
    structural = view.structural
    pending = structural.pending_or_active_count
    has_makers = bool(structural.implementation_goal_ids)
    integrate_ids = list(structural.integrate_goal_ids)
    commit_ids = list(structural.commit_goal_ids)
    all_makers_completed = structural.all_implementation_completed
    if view.event == "dag_idle":
        ok = (
            pending == 0
            and not commit_ids
            and (
                structural.any_integrate_completed
                or (all_makers_completed and has_makers and not integrate_ids)
            )
        )
    elif view.event == "goal_completed" and "integrate" in view.trigger_tags:
        ok = True
    elif (
        view.event == "goal_completed"
        and "implementation" in view.trigger_tags
        and all_makers_completed
        and has_makers
        and not integrate_ids
        and not commit_ids
    ):
        ok = True
    else:
        ok = False
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: needs_commit tags={view.trigger_tags} event={view.event}"
        ),
    )


def _resolve_ready_for_next_wave(view: _ConditionView) -> GuardResult:
    """Deprecated as a spawn barrier. Alias to
    slices_ready_to_spawn so older YAML does not withhold ready slices.
    """
    structural = view.structural
    if not _fanout_mode(structural):
        return GuardResult(
            matched=False,
            confidence=1.0,
            reasoning=("structural short-circuit: ready_for_next_wave requires fan-out mode"),
        )
    below_slice_budget = structural.below_slice_budget
    ready = structural.slices_ready_unspawned
    ok = _slices_spawn_ok(view)
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: ready_for_next_wave→slices_ready "
            f"ready={ready} below_slice_budget={below_slice_budget} event={view.event}"
        ),
    )


def _resolve_ready_to_plan(view: _ConditionView) -> GuardResult:
    structural = view.structural
    exploration_done = structural.all_exploration_terminal
    already_planned = bool(structural.implementation_goal_ids or structural.planning_goal_ids)
    if view.name == "scouts_done":
        ok = exploration_done
    else:
        # Gate once: do not re-fire after plan/implement already exists.
        ok = exploration_done and not already_planned
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: exploration_done={exploration_done} "
            f"already_planned={already_planned}"
        ),
    )


def _resolve_needs_review(view: _ConditionView) -> GuardResult:
    structural = view.structural
    pending = structural.pending_or_active_count
    commit_ids = list(structural.commit_goal_ids)
    review_ids = list(structural.review_goal_ids)
    if _fanout_mode(structural):
        # Commit gate: only review after commit completes.
        if view.event == "dag_idle":
            ok = (
                pending == 0
                and bool(commit_ids)
                and structural.all_commit_terminal
                and not review_ids
            )
        else:
            ok = view.event == "goal_completed" and "commit" in view.trigger_tags
    else:
        if view.event == "dag_idle":
            ok = False
        else:
            ok = view.event == "goal_completed" and (
                "implementation" in view.trigger_tags or "commit" in view.trigger_tags
            )
            if commit_ids and not structural.all_commit_terminal:
                ok = False
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: review_trigger tags={view.trigger_tags} event={view.event}"
        ),
    )


def _resolve_needs_qa(view: _ConditionView) -> GuardResult:
    structural = view.structural
    pending = structural.pending_or_active_count
    qa_ids = list(structural.qa_goal_ids)
    review_ids = list(structural.review_goal_ids)
    if view.event == "dag_idle":
        ok = pending == 0 and bool(review_ids) and structural.all_review_terminal and not qa_ids
    else:
        ok = view.event == "goal_completed" and "review" in view.trigger_tags
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=f"structural short-circuit: needs_qa event={view.event} review_completed={ok}",
    )


def _resolve_branch_is_stuck(view: _ConditionView) -> GuardResult:
    """Failed maker / implementation → rail replants (any rail)."""
    ok = view.event == "goal_failed" and (
        "maker" in view.trigger_tags or "implementation" in view.trigger_tags
    )
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: branch_is_stuck tags={view.trigger_tags} event={view.event}"
        ),
    )


def _resolve_architecture_failed(view: _ConditionView) -> GuardResult:
    """Failed planner/architecture → replant; not a maker retry."""
    ok = view.event == "goal_failed" and "architecture" in view.trigger_tags
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: architecture_failed tags={view.trigger_tags} "
            f"event={view.event}"
        ),
    )


def _resolve_needs_feedback(view: _ConditionView) -> GuardResult:
    """Find→optimize→verify after wave QA / verify (fan-out only)."""
    structural = view.structural
    pending = structural.pending_or_active_count
    feedback_inflight = structural.feedback_inflight
    feedback_round = structural.feedback_round
    max_feedback_rounds = structural.max_feedback_rounds
    qa_or_verify_done = structural.any_qa_completed or structural.any_verify_completed
    fanout_mode = _fanout_mode(structural)
    if view.event == "dag_idle":
        trigger_ok = qa_or_verify_done
    elif view.event in {"goal_completed", "goal_failed"}:
        trigger_ok = "qa" in view.trigger_tags or "verify" in view.trigger_tags
    else:
        trigger_ok = False
    ok = (
        fanout_mode
        and trigger_ok
        and pending == 0
        and not feedback_inflight
        and feedback_round < max_feedback_rounds
        and not structural.acceptance_met
    )
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: needs_feedback tags={view.trigger_tags} "
            f"event={view.event} fanout={fanout_mode} inflight={feedback_inflight} "
            f"round={feedback_round}/{max_feedback_rounds} "
            f"qa_or_verify_done={qa_or_verify_done}"
        ),
    )


def _resolve_needs_human(view: _ConditionView) -> GuardResult | None:
    """Tag-driven structural match; otherwise fall through to the LLM."""
    if "needs_human" not in view.trigger_tags and "cutover" not in view.trigger_tags:
        return None
    if view.event == "dag_idle":
        ok = view.structural.pending_or_active_count == 0
    else:
        ok = view.event in {"goal_completed", "goal_failed"}
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: needs_human tags={view.trigger_tags} event={view.event}"
        ),
    )


def _resolve_checker_failed_recoverable(view: _ConditionView) -> GuardResult | None:
    """Maker-checker: send_back from an independent review goal."""
    if view.event == "goal_send_back" and "review" in view.trigger_tags:
        return GuardResult(
            matched=True,
            confidence=1.0,
            reasoning="structural short-circuit: checker_failed_recoverable send_back+review",
        )
    return None


def _resolve_job_complete(view: _ConditionView) -> GuardResult:
    structural = view.structural
    pending = structural.pending_or_active_count
    reviews = list(structural.review_goal_ids)
    qas = list(structural.qa_goal_ids)
    acceptance_met = structural.acceptance_met
    fanout_mode = _fanout_mode(structural)
    # Require at least one qa terminal when qa goals exist; else pending==0.
    ok = pending == 0 and (not qas or structural.all_qa_terminal)
    if reviews and pending == 0 and not qas:
        ok = True
    # Fan-out: host maturity / operator accept latch — do not complete on
    # idle DAG alone when acceptance is unmet. Slice budget no longer
    # blocks completion once acceptance is latched (IG-732; budget only
    # gates further spawn via slices_ready_to_spawn).
    if fanout_mode and not acceptance_met:
        ok = False
    return GuardResult(
        matched=ok,
        confidence=1.0,
        reasoning=(
            f"structural short-circuit: pending_or_active_count={pending} "
            f"qa_ids={qas} reviews={reviews} "
            f"below_slice_budget={structural.below_slice_budget} "
            f"acceptance_met={acceptance_met} fanout={fanout_mode}"
        ),
    )


# Condition name → resolver. Multi-name entries (ready_to_plan family,
# needs_review/needs_check) share one resolver; names absent from the table
# fall through to the LLM path.
_STRUCTURAL_RESOLVERS: dict[str, Callable[[_ConditionView], GuardResult | None]] = {
    "architecture_ready": _resolve_architecture_ready,
    "slices_ready_to_spawn": _resolve_slices_ready_to_spawn,
    "maker_needs_merge": _resolve_maker_needs_merge,
    "maker_merged": _resolve_maker_merged,
    "wave_makers_done": _resolve_wave_makers_done,
    "needs_commit": _resolve_needs_commit,
    "ready_for_next_wave": _resolve_ready_for_next_wave,
    "ready_to_plan": _resolve_ready_to_plan,
    "ready_to_fix": _resolve_ready_to_plan,
    "scouts_done": _resolve_ready_to_plan,
    "needs_review": _resolve_needs_review,
    "needs_check": _resolve_needs_review,
    "needs_qa": _resolve_needs_qa,
    "branch_is_stuck": _resolve_branch_is_stuck,
    "architecture_failed": _resolve_architecture_failed,
    "needs_feedback": _resolve_needs_feedback,
    "needs_human": _resolve_needs_human,
    "checker_failed_recoverable": _resolve_checker_failed_recoverable,
    "job_complete": _resolve_job_complete,
}


def _structural_short_circuit(
    *,
    condition_name: str | None,
    event: str,
    trigger_tags: list[str],
    structural: StructuralFacts,
) -> GuardResult | None:
    """Resolve unambiguous LoopRail conditions from CE structural facts."""
    resolver = _STRUCTURAL_RESOLVERS.get((condition_name or "").strip())
    if resolver is None:
        return None
    return resolver(
        _ConditionView(
            name=(condition_name or "").strip(),
            event=event,
            trigger_tags=trigger_tags,
            structural=structural,
        )
    )


@dataclass
class LLMGuardEvaluator:
    """Evaluate NL rail conditions with a structured chat-model call."""

    model: Any
    soothe_config: Any | None = None
    min_confidence: float = 0.55
    role_hint: str = "fast"
    # When True, resolve clear structural cases without an LLM round-trip.
    structural_short_circuit: bool = True
    llm_calls: int = 0
    short_circuit_calls: int = 0

    async def evaluate(self, ctx: GuardContext) -> GuardResult:
        """Evaluate the condition via structured LLM call or structural short-circuit."""
        from pydantic import BaseModel, Field
        from soothe_nano.llm import (
            StructuredOutputError,
            ainvoke_structured_traced,
        )

        def _build_guard_messages(
            *,
            event: str,
            goal_id: str | None,
            trigger_tags: list[str],
            condition_name: str | None,
            structural: StructuralFacts,
            sibling_statuses: dict[str, str],
            tags_by_goal: dict[str, list[str]],
            retry_count: int,
            condition_text: str,
            goal_summary: str,
        ) -> list[BaseMessage]:
            trusted = (
                f"Event: {event}\n"
                f"Trigger goal_id: {goal_id}\n"
                f"Trigger goal tags: {trigger_tags}\n"
                f"Condition name: {condition_name or '(inline)'}\n"
                f"STRUCTURAL FACTS: {structural.as_dict()}\n"
                f"Sibling/descendant statuses (goal_id -> status): {sibling_statuses}\n"
                f"Tags by goal: {tags_by_goal}\n"
                f"Trigger goal retry_count: {retry_count}\n"
            )
            untrusted_body = (
                f"Condition text:\n{condition_text}\n\n"
                f"Trigger goal summary: {goal_summary or '(none)'}\n"
            )
            cleaned = untrusted_body if untrusted_body.endswith("\n") else f"{untrusted_body}\n"
            user_prompt = f"{trusted}\n{_UNTRUSTED_OPEN}\n{cleaned}{_UNTRUSTED_CLOSE}"
            return [
                SystemMessage(content=_GUARD_SYSTEM_FRAGMENT),
                HumanMessage(content=user_prompt),
            ]

        class _GuardMatch(BaseModel):
            """Structured LLM guard-match result."""

            matched: bool = Field(description="Whether the condition holds now")
            confidence: float = Field(
                ge=0.0,
                le=1.0,
                description="Confidence in the match decision",
            )
            reasoning: str = Field(description="Brief evidence-based rationale")

        trigger_tags: list[str] = []
        structural = StructuralFacts()
        if ctx.extras:
            trigger_tags = list(ctx.extras.get("trigger_tags") or [])
            facts = ctx.extras.get("structural")
            if facts is not None and not isinstance(facts, StructuralFacts):
                raise TypeError("extras['structural'] must be a StructuralFacts instance")
            structural = facts or StructuralFacts()

        if self.structural_short_circuit:
            short = _structural_short_circuit(
                condition_name=ctx.condition_name,
                event=ctx.event,
                trigger_tags=trigger_tags,
                structural=structural,
            )
            if short is not None:
                self.short_circuit_calls += 1
                return short

        messages = _build_guard_messages(
            event=ctx.event,
            goal_id=ctx.goal_id,
            trigger_tags=trigger_tags,
            condition_name=ctx.condition_name,
            structural=structural,
            sibling_statuses=ctx.sibling_statuses,
            tags_by_goal=ctx.tags_by_goal,
            retry_count=ctx.retry_count,
            condition_text=ctx.condition_text,
            goal_summary=ctx.goal_summary,
        )
        try:
            self.llm_calls += 1
            data = await ainvoke_structured_traced(
                self.model,
                messages,
                json_schema=_GuardMatch.model_json_schema(),
                schema_name="GuardMatch",
                soothe_config=self.soothe_config,
                purpose="rail_guard_evaluate",
                component="autopilot.rails.guards",
                phase="rail-transition",
            )
            result = _GuardMatch.model_validate(data)
        except StructuredOutputError as exc:
            return GuardResult(
                matched=False,
                confidence=0.0,
                reasoning=f"structured guard failed: {type(exc).__name__}",
            )
        except Exception as exc:  # noqa: BLE001 — fail closed for rail policy
            return GuardResult(
                matched=False,
                confidence=0.0,
                reasoning=f"guard LLM error: {type(exc).__name__}",
            )

        matched = bool(result.matched) and float(result.confidence) >= self.min_confidence
        return GuardResult(
            matched=matched,
            confidence=float(result.confidence),
            reasoning=str(result.reasoning or ""),
        )
