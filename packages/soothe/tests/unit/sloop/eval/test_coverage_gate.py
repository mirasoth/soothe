"""Unit tests for the single evidence-driven coverage gate."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from soothe.config.models import DecomposeLoopConfig, EvalLoopConfig
from soothe.context.engine import ContextEngine
from soothe.context.models import (
    CoverageSignal,
    GoalNode,
    StepCloseReport,
    StepExecution,
    StepNode,
)
from soothe.sloop.eval.coverage_gate import (
    _is_toolless_single_leaf,
    _stagnated,
    _unconsumed_signals,
    audit_signals,
    build_evidence,
    decide_coverage_eval,
    evidence_fingerprint,
)
from soothe.sloop.eval.eval_decision import EvalDecision
from soothe.sloop.orchestrator.runtime_context import (
    LoopPhaseScratch,
    LoopRuntimeContext,
)
from soothe.sloop.stations.decompose.root_eval import RootEvalNode

_DECIDER = "soothe.sloop.eval.eval_decision.decide_eval_required"


def _goal_sync(ce: ContextEngine, goal: Any):
    if isinstance(goal, str):
        return ce.get_goal_sync(goal)
    ce._dag.add_goal(goal)
    return ce.get_goal_sync(goal.id)


def _add_leaf(goal: Any, *, close: bool = True) -> None:
    goal.steps.nodes["S1"] = StepNode(
        id="S1",
        description="do the work",
        status="completed",
        close_report=(
            StepCloseReport(goal_portion_complete=True, early_exit=False) if close else None
        ),
        execution=StepExecution(tool_call_count=3),
    )


def _ctx_with_ce(
    ce: ContextEngine,
    goal_id: str,
    *,
    task_complexity: str | None = None,
) -> LoopRuntimeContext:
    routing = (
        SimpleNamespace(task_complexity=task_complexity) if task_complexity is not None else None
    )
    loop_state = SimpleNamespace(
        goal="do the work",
        goal_user_submission="do the work",
        iteration=0,
        max_iterations=99,
        current_decision=None,
        plan_id=None,
        step_results=[],
        routing_classification=routing,
    )
    strange_loop = SimpleNamespace(
        config=SimpleNamespace(
            agent=SimpleNamespace(
                loop=SimpleNamespace(
                    decompose=DecomposeLoopConfig(max_waves=10),
                    eval=EvalLoopConfig(),
                    max_step_retries=2,
                )
            )
        ),
        _fast_llm=None,
    )
    checkpoint = SimpleNamespace(
        thread_health_metrics=SimpleNamespace(consecutive_rate_limit_errors=0),
    )
    ctx = LoopRuntimeContext(
        strange_loop=strange_loop,  # type: ignore[arg-type]
        state_manager=MagicMock(),
        plan_manager=MagicMock(),
        checkpoint=checkpoint,  # type: ignore[arg-type]
        goal_record=None,
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=loop_state,  # type: ignore[arg-type]
        emit=AsyncMock(),
        ce=ce,
        ce_goal_id=goal_id,
        scratch=LoopPhaseScratch(),
    )
    ctx.interaction_mode = None  # type: ignore[method-assign]
    return ctx


class TestEvidenceBundle:
    def test_clean_leaf_evidence(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        evidence = build_evidence(goal)
        assert evidence["action_count"] == 1
        assert evidence["goal_portion_complete_all"] is True
        assert evidence["early_exit_count"] == 0
        assert evidence["deferred_item_count"] == 0
        assert evidence["structural_eval_required"] is False
        assert evidence["audit_signal_count"] == 0
        assert evidence["latest_signal_kind"] is None

    def test_gap_signal_is_counted(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.coverage_signals.append(
            CoverageSignal(goal_id=goal.id, kind="coverage_gap", confidence=0.9)
        )
        evidence = build_evidence(goal)
        assert evidence["audit_signal_count"] == 1
        assert evidence["latest_signal_kind"] == "coverage_gap"


class TestAuditSignals:
    def test_recency_override_suppresses_older_stalled(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.coverage_signals.append(
            CoverageSignal(goal_id=goal.id, kind="stalled", confidence=0.9)
        )
        goal.coverage_signals.append(
            CoverageSignal(goal_id=goal.id, kind="goal_likely_complete", confidence=0.9)
        )
        assert audit_signals(goal) == []

    def test_semantic_gap_always_audits(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        signal = CoverageSignal(goal_id=goal.id, kind="scope_drift", confidence=0.4)
        goal.coverage_signals.append(signal)
        assert audit_signals(goal) == [signal]

    def test_toolless_single_leaf(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.steps.nodes["S1"].execution.tool_call_count = 0
        assert _is_toolless_single_leaf(goal) is True


class TestZeroCostSkips:
    @pytest.mark.asyncio
    async def test_minimal_short_circuits_without_model(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        ctx = _ctx_with_ce(ce, goal.id, task_complexity="minimal")
        with patch(_DECIDER, AsyncMock()) as model:
            assert await decide_coverage_eval(ctx, goal, "do the work", None) is False
        model.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_toolless_leaf_short_circuits_without_model(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.steps.nodes["S1"].execution.tool_call_count = 0
        ctx = _ctx_with_ce(ce, goal.id)
        with patch(_DECIDER, AsyncMock()) as model:
            assert await decide_coverage_eval(ctx, goal, "do the work", None) is False
        model.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_high_confidence_completion_short_circuits_without_model(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.coverage_signals.append(
            CoverageSignal(goal_id=goal.id, kind="goal_likely_complete", confidence=0.92)
        )
        ctx = _ctx_with_ce(ce, goal.id)
        with patch(_DECIDER, AsyncMock()) as model:
            assert await decide_coverage_eval(ctx, goal, "do the work", None) is False
        model.assert_not_awaited()
        refreshed = _goal_sync(ce, goal.id)
        assert refreshed.coverage_signals[-1].consumed_by == "root_eval"

    @pytest.mark.asyncio
    async def test_completion_below_bar_does_not_short_circuit(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.coverage_signals.append(
            CoverageSignal(goal_id=goal.id, kind="goal_likely_complete", confidence=0.7)
        )
        ctx = _ctx_with_ce(ce, goal.id)
        with patch(
            _DECIDER,
            AsyncMock(return_value=EvalDecision(should_run_eval=False, reasoning="covered")),
        ) as model:
            assert await decide_coverage_eval(ctx, goal, "do the work", None) is False
        model.assert_awaited_once()


class TestDecisionChain:
    @pytest.mark.asyncio
    async def test_evidence_and_signals_reach_model(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.coverage_signals.append(
            CoverageSignal(goal_id=goal.id, kind="stalled", confidence=0.9)
        )
        ctx = _ctx_with_ce(ce, goal.id)
        decision = EvalDecision(should_run_eval=True, reasoning="uncertain")
        with patch(_DECIDER, AsyncMock(return_value=decision)) as model:
            assert await decide_coverage_eval(ctx, goal, "do the work", None) is True
        kwargs = model.await_args.kwargs
        assert kwargs["evidence"]["action_count"] == 1
        assert kwargs["evidence"]["latest_signal_kind"] == "stalled"
        assert any("kind=stalled" in line for line in kwargs["pce_evidence"])

    @pytest.mark.asyncio
    async def test_skip_consumes_signals(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.coverage_signals.append(
            CoverageSignal(goal_id=goal.id, kind="stalled", confidence=0.9)
        )
        ctx = _ctx_with_ce(ce, goal.id)
        decision = EvalDecision(should_run_eval=False, reasoning="noise")
        with patch(_DECIDER, AsyncMock(return_value=decision)):
            assert await decide_coverage_eval(ctx, goal, "do the work", None) is False
        refreshed = _goal_sync(ce, goal.id)
        assert all(s.consumed_by == "root_eval" for s in refreshed.coverage_signals)

    @pytest.mark.asyncio
    async def test_run_keeps_signals_for_envelope(self) -> None:
        """The evidence that triggered the audit must reach the Eval envelope."""
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.coverage_signals.append(
            CoverageSignal(goal_id=goal.id, kind="coverage_gap", confidence=0.9)
        )
        ctx = _ctx_with_ce(ce, goal.id)
        decision = EvalDecision(should_run_eval=True, reasoning="gap")
        with patch(_DECIDER, AsyncMock(return_value=decision)):
            assert await decide_coverage_eval(ctx, goal, "do the work", None) is True
        refreshed = _goal_sync(ce, goal.id)
        assert _unconsumed_signals(refreshed)

    @pytest.mark.asyncio
    async def test_stagnation_finalizes_instead_of_reaudit(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        prior = StepNode(
            id="E1",
            description="Evaluate user-goal coverage",
            status="completed",
            kind="eval",
            plan_iteration=1,
            execution=StepExecution(
                outcome={"evidence_fingerprint": evidence_fingerprint(build_evidence(goal))}
            ),
        )
        goal.steps.nodes[prior.id] = prior
        ctx = _ctx_with_ce(ce, goal.id)
        with patch(_DECIDER, AsyncMock()) as model:
            assert await decide_coverage_eval(ctx, goal, "do the work", prior) == "stagnated"
        model.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_changed_envelope_is_not_stagnant(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        prior = StepNode(
            id="E1",
            description="Evaluate user-goal coverage",
            status="completed",
            kind="eval",
            plan_iteration=1,
            execution=StepExecution(outcome={"evidence_fingerprint": "stale-fingerprint"}),
        )
        goal.steps.nodes[prior.id] = prior
        ctx = _ctx_with_ce(ce, goal.id)
        decision = EvalDecision(should_run_eval=False, reasoning="covered")
        with patch(_DECIDER, AsyncMock(return_value=decision)) as model:
            assert await decide_coverage_eval(ctx, goal, "do the work", prior) is False
        model.assert_awaited_once()


class TestStagnationFingerprint:
    """The fingerprint recorded at Eval insertion must survive recomposition."""

    @staticmethod
    def _goal_with_leaf() -> Any:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        return goal

    @staticmethod
    def _completed_eval(fingerprint: str) -> StepNode:
        return StepNode(
            id="E1",
            description="Evaluate user-goal coverage",
            status="completed",
            kind="eval",
            plan_iteration=1,
            execution=StepExecution(outcome={"evidence_fingerprint": fingerprint}),
        )

    def test_recording_before_the_eval_node_exists_still_matches(self) -> None:
        """Evidence recomposed around the completed Eval node equals the insert-time one."""
        goal = self._goal_with_leaf()
        recorded = evidence_fingerprint(build_evidence(goal))
        prior = self._completed_eval(recorded)
        goal.steps.nodes[prior.id] = prior
        assert _stagnated(build_evidence(goal), prior) is True

    def test_new_completed_leaf_breaks_stagnation(self) -> None:
        """Real work landing after the audit must not read as unchanged evidence."""
        goal = self._goal_with_leaf()
        prior = self._completed_eval(evidence_fingerprint(build_evidence(goal)))
        goal.steps.nodes[prior.id] = prior
        goal.steps.nodes["S2"] = StepNode(
            id="S2",
            description="more work",
            status="completed",
            close_report=StepCloseReport(goal_portion_complete=True, early_exit=False),
            execution=StepExecution(tool_call_count=2),
        )
        assert _stagnated(build_evidence(goal), prior) is False


class TestRootEvalIntegration:
    @pytest.mark.asyncio
    async def test_gap_signal_inserts_eval_with_signal_evidence(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        goal.coverage_signals.append(
            CoverageSignal(goal_id=goal.id, kind="coverage_gap", confidence=0.9)
        )
        ctx = _ctx_with_ce(ce, goal.id)
        with patch(_DECIDER, AsyncMock()):
            result = await RootEvalNode()(ctx, {})
        assert result["root_eval_route"] == "dispatch"
        refreshed = _goal_sync(ce, goal.id)
        eval_nodes = [n for n in refreshed.steps.nodes.values() if n.kind == "eval"]
        assert len(eval_nodes) == 1
        assert "kind=coverage_gap" in eval_nodes[0].full_description

    @pytest.mark.asyncio
    async def test_complex_label_no_longer_hard_forces(self) -> None:
        """Complexity is evidence, not a gate: the decision model is consulted."""
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        ctx = _ctx_with_ce(ce, goal.id, task_complexity="complex")
        decision = EvalDecision(should_run_eval=False, reasoning="covered")
        with patch(_DECIDER, AsyncMock(return_value=decision)) as model:
            result = await RootEvalNode()(ctx, {})
        assert result["root_eval_route"] == "finalize"
        assert model.await_args.kwargs["evidence"]["task_complexity"] == "complex"


class TestEvidenceWindow:
    """Hard-trigger evidence windows to the latest Eval round.

    Regression: a round-1 early exit accumulated forever, hard-forcing an
    audit at every later boundary; the stagnation guard never fired.
    """

    @staticmethod
    def _completed(
        step_id: str,
        *,
        plan_iteration: int,
        early_exit: bool = False,
        deferred: int = 0,
        parent_step_id: str | None = None,
    ) -> StepNode:
        return StepNode(
            id=step_id,
            description=f"work {step_id}",
            status="completed",
            parent_step_id=parent_step_id,
            plan_iteration=plan_iteration,
            close_report=StepCloseReport(
                goal_portion_complete=not early_exit,
                early_exit=early_exit,
                deferred_items=[
                    {"description": f"deferred {i}", "claimed_in_scope": True}
                    for i in range(deferred)
                ],
            ),
            execution=StepExecution(tool_call_count=1),
        )

    def test_old_early_exit_not_counted_after_new_eval_round(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        goal.steps.nodes["E1"] = StepNode(
            id="E1", description="audit", kind="eval", status="decomposed", plan_iteration=1
        )
        # R1 was spawned by E1 and closed with a gap.
        goal.steps.nodes["R1"] = self._completed(
            "R1", plan_iteration=1, early_exit=True, deferred=2, parent_step_id="E1"
        )
        goal.steps.nodes["E2"] = StepNode(
            id="E2", description="audit", kind="eval", status="decomposed", plan_iteration=2
        )
        # R2 was spawned by E2 and closed clean.
        goal.steps.nodes["R2"] = self._completed("R2", plan_iteration=2, parent_step_id="E2")

        evidence = build_evidence(goal)
        assert evidence["early_exit_count"] == 0
        assert evidence["deferred_item_count"] == 0
        # The cumulative fields the decision chain reads stay intact.
        assert evidence["close_report_count"] == 2
        assert evidence["goal_portion_complete_all"] is False

    def test_new_early_exit_in_latest_round_still_hard_triggers(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        goal.steps.nodes["E2"] = StepNode(
            id="E2", description="audit", kind="eval", status="decomposed", plan_iteration=2
        )
        goal.steps.nodes["R2"] = self._completed(
            "R2", plan_iteration=2, early_exit=True, deferred=1, parent_step_id="E2"
        )

        evidence = build_evidence(goal)
        assert evidence["early_exit_count"] == 1
        assert evidence["deferred_item_count"] == 1

    def test_fresh_exit_from_pre_eval_wave_not_excluded_by_eval_iteration(self) -> None:
        """A wave created before any Eval but closed after Eval insertion counts.

        The first wave is stamped iteration 0; the Eval inserted after it is
        iteration 1. A numeric `>= 1` window dropped such a wave's fresh early
        exit even though no prior Eval had ever spawned it.
        """
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        goal.steps.nodes["R0"] = self._completed(
            "R0", plan_iteration=0, early_exit=True, deferred=1
        )
        goal.steps.nodes["E1"] = StepNode(
            id="E1", description="audit", kind="eval", status="decomposed", plan_iteration=1
        )

        evidence = build_evidence(goal)
        assert evidence["early_exit_count"] == 1
        assert evidence["deferred_item_count"] == 1

    def test_older_eval_round_excluded_even_with_later_iteration(self) -> None:
        """A step descended from an earlier Eval stays out of the current window."""
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        goal.steps.nodes["E1"] = StepNode(
            id="E1", description="audit", kind="eval", status="decomposed", plan_iteration=1
        )
        # R1 and its child R1b belong to E1's round; R1b carries a later
        # iteration but must still be excluded once E2 exists.
        goal.steps.nodes["R1"] = self._completed("R1", plan_iteration=1, parent_step_id="E1")
        goal.steps.nodes["R1b"] = self._completed(
            "R1b", plan_iteration=3, early_exit=True, deferred=2, parent_step_id="R1"
        )
        goal.steps.nodes["E2"] = StepNode(
            id="E2", description="audit", kind="eval", status="decomposed", plan_iteration=2
        )
        goal.steps.nodes["R2"] = self._completed(
            "R2", plan_iteration=2, early_exit=True, deferred=1, parent_step_id="E2"
        )

        evidence = build_evidence(goal)
        assert evidence["early_exit_count"] == 1
        assert evidence["deferred_item_count"] == 1

    def test_no_eval_round_counts_everything(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        goal.steps.nodes["R0"] = self._completed("R0", plan_iteration=0, early_exit=True)

        evidence = build_evidence(goal)
        assert evidence["early_exit_count"] == 1

    def test_first_eval_decays_pre_eval_wave_once_it_spawns_a_round(self) -> None:
        """A pre-Eval early exit stops hard-triggering after its audit round.

        The first Eval audits the iteration-0 wave. Once that Eval spawns its
        own continuation steps, the old wave is stale: counting it forever was
        the original failure (the stagnation guard never fired).
        """
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        goal.steps.nodes["R0"] = self._completed(
            "R0", plan_iteration=0, early_exit=True, deferred=2
        )
        goal.steps.nodes["E1"] = StepNode(
            id="E1", description="audit", kind="eval", status="decomposed", plan_iteration=1
        )
        goal.steps.nodes["R1"] = self._completed("R1", plan_iteration=1, parent_step_id="E1")

        evidence = build_evidence(goal)
        assert evidence["early_exit_count"] == 0
        assert evidence["deferred_item_count"] == 0

    def test_latest_eval_without_children_keeps_audited_wave_current(self) -> None:
        """Before the latest Eval spawns work, its audited wave is still current."""
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        goal.steps.nodes["R0"] = self._completed(
            "R0", plan_iteration=0, early_exit=True, deferred=1
        )
        goal.steps.nodes["E1"] = StepNode(
            id="E1", description="audit", kind="eval", status="decomposed", plan_iteration=1
        )

        evidence = build_evidence(goal)
        assert evidence["early_exit_count"] == 1
        assert evidence["deferred_item_count"] == 1

    def test_pending_eval_keeps_audited_round_current(self) -> None:
        """A just-inserted Eval audits the previous round until it spawns work.

        `root_eval` stamps the new Eval one iteration above the wave it audits
        and inserts it as `pending`. Until that Eval spawns continuation steps,
        the round it is auditing must stay in the window — a fresh early exit
        there still hard-triggers. An empty window here would silently drop the
        very evidence the audit is about to inspect.
        """
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        goal.steps.nodes["E1"] = StepNode(
            id="E1", description="audit", kind="eval", status="decomposed", plan_iteration=1
        )
        # Round 1 is superseded and must not count.
        goal.steps.nodes["R1"] = self._completed(
            "R1", plan_iteration=1, early_exit=True, deferred=3, parent_step_id="E1"
        )
        goal.steps.nodes["E2"] = StepNode(
            id="E2", description="audit", kind="eval", status="decomposed", plan_iteration=2
        )
        # Round 2 is what the pending E3 is about to audit; its gap is current.
        goal.steps.nodes["R2"] = self._completed(
            "R2", plan_iteration=2, early_exit=True, deferred=1, parent_step_id="E2"
        )
        goal.steps.nodes["E3"] = StepNode(
            id="E3", description="audit", kind="eval", status="pending", plan_iteration=3
        )

        evidence = build_evidence(goal)
        assert evidence["early_exit_count"] == 1
        assert evidence["deferred_item_count"] == 1

    def test_pending_eval_audited_round_deep_children_count(self) -> None:
        """All steps of the audited wave, including nested children, count."""
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        goal.steps.nodes["E1"] = StepNode(
            id="E1", description="audit", kind="eval", status="decomposed", plan_iteration=1
        )
        goal.steps.nodes["R1"] = self._completed("R1", plan_iteration=1, parent_step_id="E1")
        goal.steps.nodes["E2"] = StepNode(
            id="E2", description="audit", kind="eval", status="decomposed", plan_iteration=2
        )
        goal.steps.nodes["R2"] = self._completed("R2", plan_iteration=2, parent_step_id="E2")
        goal.steps.nodes["R2b"] = self._completed(
            "R2b", plan_iteration=3, early_exit=True, deferred=2, parent_step_id="R2"
        )
        goal.steps.nodes["E3"] = StepNode(
            id="E3", description="audit", kind="eval", status="pending", plan_iteration=3
        )

        evidence = build_evidence(goal)
        assert evidence["early_exit_count"] == 1
        assert evidence["deferred_item_count"] == 2


class TestEvalInsertionConsumesSignals:
    """A triggering signal's job ends when it reaches the auditor."""

    @pytest.mark.asyncio
    async def test_gap_signal_consumed_when_eval_inserted(self) -> None:
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        signal = CoverageSignal(goal_id=goal.id, kind="coverage_gap", confidence=0.9)
        goal.coverage_signals.append(signal)
        ctx = _ctx_with_ce(ce, goal.id, task_complexity="complex")

        with patch(_DECIDER, AsyncMock()) as model:
            # The audit-requiring signal is hard evidence — no model call.
            result = await RootEvalNode()(ctx, {})
        model.assert_not_awaited()
        assert result["root_eval_route"] == "dispatch"
        refreshed = _goal_sync(ce, goal.id)
        assert refreshed.coverage_signals[-1].consumed_by == "eval"

    @pytest.mark.asyncio
    async def test_non_trigger_signal_stays_as_evidence(self) -> None:
        """`stalled` is evidence, not a trigger — the insert must not consume it."""
        ce = ContextEngine()
        goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
        _add_leaf(goal)
        # Windowed hard evidence: an early exit with no eval round yet.
        goal.steps.nodes["S1"].close_report = StepCloseReport(
            goal_portion_complete=False, early_exit=True
        )
        stalled = CoverageSignal(goal_id=goal.id, kind="stalled", confidence=0.9)
        goal.coverage_signals.append(stalled)
        ctx = _ctx_with_ce(ce, goal.id, task_complexity="complex")

        with patch(_DECIDER, AsyncMock()) as model:
            result = await RootEvalNode()(ctx, {})
        model.assert_not_awaited()
        assert result["root_eval_route"] == "dispatch"
        refreshed = _goal_sync(ce, goal.id)
        assert refreshed.coverage_signals[-1].consumed_by is None


@pytest.mark.asyncio
async def test_stagnation_fires_after_a_real_eval_round() -> None:
    """The next boundary recomposes evidence; an unchanged round is stagnant."""
    ce = ContextEngine()
    goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
    _add_leaf(goal)
    ctx = _ctx_with_ce(ce, goal.id)

    decision = EvalDecision(should_run_eval=True, reasoning="audit")
    with patch(_DECIDER, AsyncMock(return_value=decision)):
        result = await RootEvalNode()(ctx, {})
    assert result["root_eval_route"] == "dispatch"

    refreshed = _goal_sync(ce, goal.id)
    eval_node = next(n for n in refreshed.steps.nodes.values() if n.kind == "eval")
    assert eval_node.coverage_evidence_fingerprint

    # The audit round completes without producing new work evidence.
    eval_node.status = "completed"
    eval_node.execution = StepExecution(
        outcome={"evidence_fingerprint": eval_node.coverage_evidence_fingerprint}
    )

    with patch(_DECIDER, AsyncMock()) as model:
        assert await decide_coverage_eval(ctx, refreshed, "do the work", eval_node) == "stagnated"
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_work_evidence_is_not_stagnant() -> None:
    """A completed round with new work evidence still reaches the decision chain."""
    ce = ContextEngine()
    goal = _goal_sync(ce, GoalNode(description="do the work", status="active"))
    _add_leaf(goal)
    ctx = _ctx_with_ce(ce, goal.id)

    decision = EvalDecision(should_run_eval=True, reasoning="audit")
    with patch(_DECIDER, AsyncMock(return_value=decision)):
        await RootEvalNode()(ctx, {})

    refreshed = _goal_sync(ce, goal.id)
    eval_node = next(n for n in refreshed.steps.nodes.values() if n.kind == "eval")
    eval_node.status = "completed"
    eval_node.execution = StepExecution(
        outcome={"evidence_fingerprint": eval_node.coverage_evidence_fingerprint}
    )
    # New work landed after the audited round.
    refreshed.steps.nodes["S2"] = StepNode(
        id="S2",
        description="more work",
        status="completed",
        close_report=StepCloseReport(goal_portion_complete=True, early_exit=False),
        execution=StepExecution(tool_call_count=1),
    )

    follow_up = EvalDecision(should_run_eval=False, reasoning="covered")
    with patch(_DECIDER, AsyncMock(return_value=follow_up)) as model:
        assert await decide_coverage_eval(ctx, refreshed, "do the work", eval_node) is False
    model.assert_awaited_once()
