"""Eval continuation dedup, backlink persistence, and verdict lineage (IG-843).

Loop 9ed4 regression: the Eval re-proposed the same scope three times under
reworded titles (IQR-02 → ILI-01 → OVI-02) because the only structural guard
fingerprinted the whole subtask set, and the previous rounds' verdicts never
reached the next envelope. Continuations now dedup per subtask against
existing action nodes, carry a structured `derived_from_step_ids` backlink,
and the eval parent's verdict-bearing execution survives the decomposed
transition.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe.config.models import DecomposeLoopConfig, EvalLoopConfig
from soothe.context.decomposition import DecompositionProposal, ProposedSubtask
from soothe.context.engine import ContextEngine
from soothe.context.models import StepNode
from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch, LoopRuntimeContext
from soothe.sloop.state.schemas import StepExecutionRecord
from soothe.sloop.stations.decompose.reconcile_node import ReconcileNode
from soothe.sloop.stations.decompose.root_eval import _eval_envelope
from soothe.sloop.stations.execute.record_progress import attach_decompose_parent_execution


def _ctx_with_ce(ce: ContextEngine, goal_id: str, *, goal: str = "do work") -> LoopRuntimeContext:
    loop_state = SimpleNamespace(
        goal=goal,
        goal_user_submission=goal,
        iteration=0,
        max_iterations=8,
        current_decision=None,
        plan_id=None,
        step_results=[],
    )
    strange_loop = SimpleNamespace(
        config=SimpleNamespace(
            agent=SimpleNamespace(
                loop=SimpleNamespace(
                    decompose=DecomposeLoopConfig(),
                    eval=EvalLoopConfig(),
                    max_step_retries=2,
                )
            )
        )
    )
    checkpoint = SimpleNamespace(
        thread_health_metrics=SimpleNamespace(consecutive_rate_limit_errors=0),
    )
    return LoopRuntimeContext(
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


async def _make_goal(ce: ContextEngine, existing: list[StepNode]) -> str:
    goal = await ce.create_goal("do work", loop_id="L1")
    for node in existing:
        await ce.add_step(goal.id, node)
    return goal.id


async def _run_reconcile(ce: ContextEngine, goal_id: str, proposal: DecompositionProposal):
    ctx = _ctx_with_ce(ce, goal_id)
    ctx.scratch.decompose_proposals = [proposal]
    return await ReconcileNode()(ctx, {})


@pytest.mark.asyncio
async def test_duplicate_subtask_dropped_but_new_one_committed() -> None:
    """A reworded-or-identical duplicate is dropped per subtask; siblings live."""
    ce = ContextEngine()
    goal_id = await _make_goal(
        ce,
        [
            StepNode(id="ROOT", description="root", status="active"),
            StepNode(id="EVAL-1", description="audit", kind="eval", status="active"),
            StepNode(
                id="ILI-01",
                description="Close the uncovered CE status-mutation paths",
                status="completed",
                parent_step_id="EVAL-1",
            ),
        ],
    )

    result = await _run_reconcile(
        ce,
        goal_id,
        DecompositionProposal(
            parent_step_id="EVAL-1",
            subtasks=[
                # Exact duplicate of the completed ILI-01 title.
                ProposedSubtask(description="Close the uncovered CE status-mutation paths"),
                # Genuinely new continuation.
                ProposedSubtask(description="Wire duration metadata into step cards"),
            ],
        ),
    )

    goal = await ce.get_goal(goal_id)
    new_ids = [
        sid
        for sid, node in goal.steps.nodes.items()
        if node.parent_step_id == "EVAL-1" and sid != "ILI-01"
    ]
    assert len(new_ids) == 1
    assert result["reconcile_route"] == "dispatch"
    committed = goal.steps.nodes[new_ids[0]]
    assert committed.description == "Wire duration metadata into step cards"


@pytest.mark.asyncio
async def test_all_duplicate_subtasks_reject_the_eval() -> None:
    """Every subtask duplicating existing work → identical_eval_continuation."""
    ce = ContextEngine()
    goal_id = await _make_goal(
        ce,
        [
            StepNode(id="ROOT", description="root", status="active"),
            StepNode(id="EVAL-1", description="audit", kind="eval", status="active"),
            StepNode(
                id="ILI-01",
                description="Close the uncovered CE status-mutation paths",
                status="completed",
                parent_step_id="EVAL-1",
            ),
        ],
    )

    await _run_reconcile(
        ce,
        goal_id,
        DecompositionProposal(
            parent_step_id="EVAL-1",
            subtasks=[
                ProposedSubtask(description="Close the uncovered CE status-mutation paths"),
                # Different case/whitespace — the same normalized key.
                ProposedSubtask(description="  close the UNCOVERED ce status-mutation paths "),
            ],
        ),
    )

    goal = await ce.get_goal(goal_id)
    eval_node = goal.steps.nodes["EVAL-1"]
    assert eval_node.status == "failed"
    outcome = eval_node.execution.outcome if eval_node.execution else {}
    assert outcome.get("coverage") == "failed"
    assert "identical_eval_continuation" in str(outcome.get("rejected_proposals"))


@pytest.mark.asyncio
async def test_failed_steps_are_not_in_the_dedup_base() -> None:
    """Re-proposing a FAILED step's scope is a legitimate retry, not a dupe."""
    ce = ContextEngine()
    goal_id = await _make_goal(
        ce,
        [
            StepNode(id="ROOT", description="root", status="active"),
            StepNode(id="EVAL-1", description="audit", kind="eval", status="active"),
            StepNode(
                id="ILI-01",
                description="Close the uncovered CE status-mutation paths",
                status="failed",
                parent_step_id="EVAL-1",
            ),
        ],
    )

    await _run_reconcile(
        ce,
        goal_id,
        DecompositionProposal(
            parent_step_id="EVAL-1",
            subtasks=[
                ProposedSubtask(description="Close the uncovered CE status-mutation paths"),
            ],
        ),
    )

    goal = await ce.get_goal(goal_id)
    children = [
        node
        for node in goal.steps.nodes.values()
        if node.parent_step_id == "EVAL-1" and node.id != "ILI-01"
    ]
    assert len(children) == 1
    assert children[0].status == "pending"


@pytest.mark.asyncio
async def test_superseded_steps_are_not_in_the_dedup_base() -> None:
    """A superseded step's work never ran — its title must not block a
    legitimate re-proposal (review finding: over-inclusive dedup base)."""
    ce = ContextEngine()
    goal_id = await _make_goal(
        ce,
        [
            StepNode(id="ROOT", description="root", status="active"),
            StepNode(id="EVAL-1", description="audit", kind="eval", status="active"),
            StepNode(
                id="OLD-01",
                description="Close the uncovered CE status-mutation paths",
                status="superseded",
                parent_step_id="EVAL-1",
            ),
        ],
    )

    await _run_reconcile(
        ce,
        goal_id,
        DecompositionProposal(
            parent_step_id="EVAL-1",
            subtasks=[
                ProposedSubtask(description="Close the uncovered CE status-mutation paths"),
            ],
        ),
    )

    goal = await ce.get_goal(goal_id)
    children = [
        node
        for node in goal.steps.nodes.values()
        if node.parent_step_id == "EVAL-1" and node.id != "OLD-01"
    ]
    assert len(children) == 1
    assert children[0].status == "pending"


@pytest.mark.asyncio
async def test_derived_from_step_ids_persist_on_committed_nodes() -> None:
    """The structured backlink lands on the committed StepNode."""
    ce = ContextEngine()
    goal_id = await _make_goal(
        ce,
        [
            StepNode(id="ROOT", description="root", status="active"),
            StepNode(id="EVAL-1", description="audit", kind="eval", status="active"),
        ],
    )

    await _run_reconcile(
        ce,
        goal_id,
        DecompositionProposal(
            parent_step_id="EVAL-1",
            subtasks=[
                ProposedSubtask(
                    description="Verify remaining paths",
                    derived_from_step_ids=["IQR-02", "ILI-01"],
                ),
            ],
        ),
    )

    goal = await ce.get_goal(goal_id)
    committed = [
        node
        for node in goal.steps.nodes.values()
        if node.parent_step_id == "EVAL-1" and node.status == "pending"
    ][0]
    assert committed.derived_from_step_ids == ["IQR-02", "ILI-01"]


@pytest.mark.asyncio
async def test_attach_decompose_parent_execution_keeps_status_and_verdict() -> None:
    """The eval parent's execution attaches without the completed flip."""
    ce = ContextEngine()
    goal_id = await _make_goal(
        ce,
        [StepNode(id="EVAL-1", description="audit", kind="eval", status="active")],
    )
    record = StepExecutionRecord(
        step_id="EVAL-1",
        success=True,
        output="",
        duration_ms=42,
        tool_call_count=1,
        thread_id="t",
        outcome={
            "coverage_verdict": {"complete": False, "reasoning": "gap remains"},
        },
    )

    await attach_decompose_parent_execution(ce, goal_id, record)

    goal = await ce.get_goal(goal_id)
    node = goal.steps.nodes["EVAL-1"]
    # RECONCILE still owns the transition — the status is untouched.
    assert node.status == "active"
    assert node.execution is not None
    assert node.execution.outcome["coverage_verdict"]["reasoning"] == "gap remains"


@pytest.mark.asyncio
async def test_attach_without_ce_or_goal_is_noop() -> None:
    record = StepExecutionRecord(
        step_id="EVAL-1", success=True, output="", duration_ms=1, thread_id="t"
    )
    await attach_decompose_parent_execution(None, None, record)
    ce = ContextEngine()
    await attach_decompose_parent_execution(ce, "missing-goal", record)


def test_eval_envelope_renders_verdict_lineage_and_backlink() -> None:
    """The envelope shows each eval round's verdict, spawned steps, and the
    derived_from backlink so the next audit cannot re-propose blind."""
    eval_node = StepNode(
        id="AMJ-EVAL",
        description="Evaluate user-goal coverage",
        kind="eval",
        status="decomposed",
        parent_step_id="ROOT",
    )
    eval_node.execution = SimpleNamespace(  # type: ignore[assignment]
        outcome={
            "coverage_verdict": {
                "complete": False,
                "reasoning": "claim_goal/recover still mutate without events",
            }
        }
    )
    child = StepNode(
        id="ILI-01",
        description="Close the uncovered CE status-mutation paths",
        status="completed",
        parent_step_id="AMJ-EVAL",
    )
    child.close_report = SimpleNamespace(
        goal_portion_complete=False, model_dump=lambda: {"goal_portion_complete": False}
    )
    child.derived_from_step_ids = ["IQR-02"]
    root = StepNode(id="ROOT", description="Execute user goal", status="completed")

    envelope = _eval_envelope("the goal", [root, eval_node, child])

    assert "verdict=complete=False" in envelope
    assert "claim_goal/recover still mutate without events" in envelope
    assert "spawned=ILI-01[completed, goal_portion_complete=False]: Close the uncovered" in (
        envelope
    )
    assert "derived_from=['IQR-02']" in envelope


def test_eval_envelope_outcome_is_compact() -> None:
    """IG-843 cost: the full outcome dict (envelope briefs, prior-AI tails)
    rides the ledger; the audit prompt renders only a bounded preview."""
    from soothe.sloop.stations.decompose.root_eval import _OUTCOME_PREVIEW_CAP

    node = StepNode(id="A-01", description="work", status="completed")
    node.execution = SimpleNamespace(  # type: ignore[assignment]
        outcome={
            "tool_name": "run_command",
            "tools_completed": 83,
            "step_input": "HUMAN ENVELOPE " + "x" * 40_000,
            "prior_ai_output": "prior tail " + "y" * 20_000,
            "output_summary": {"first": "traced " + "z" * 5_000, "last": ""},
            "step_close_report": {"goal_portion_complete": True, "early_exit": False},
        }
    )

    envelope = _eval_envelope("the goal", [node])

    assert "step_input" not in envelope
    assert "prior_ai_output" not in envelope
    assert "last_tool=run_command" in envelope
    assert "tools_completed=83" in envelope
    # The output preview is bounded and single-line.
    assert "xxxx" not in envelope
    assert "output_preview=" in envelope
    assert len(envelope) < 2_000
    assert _OUTCOME_PREVIEW_CAP <= 400
