"""StructuralFacts contract: interpreter → guards single shape (B3 P2).

The facts dict (39 keys, `.get()` fallbacks at every read, a dead
`wave_below_max` alias) became a frozen dataclass; `as_dict()` is the only
rendering at the LLM prompt boundary and must keep the legacy key order so
prompt bytes do not move.
"""

from __future__ import annotations

import dataclasses

import pytest

from soothe.rails.guards import (
    _STRUCTURAL_RESOLVERS,
    LLMGuardEvaluator,
    StructuralFacts,
    _structural_short_circuit,
)

# The order the legacy interpreter literal (and thus the prompt) used.
_LEGACY_KEY_ORDER = [
    "job_id",
    "exploration_goal_ids",
    "planning_goal_ids",
    "architecture_goal_ids",
    "implementation_goal_ids",
    "integrate_goal_ids",
    "commit_goal_ids",
    "review_goal_ids",
    "qa_goal_ids",
    "feedback_goal_ids",
    "all_exploration_terminal",
    "all_architecture_terminal",
    "all_implementation_terminal",
    "all_implementation_completed",
    "all_integrate_terminal",
    "all_commit_terminal",
    "all_review_terminal",
    "all_qa_terminal",
    "any_qa_completed",
    "any_verify_completed",
    "any_integrate_completed",
    "feedback_inflight",
    "feedback_round",
    "max_feedback_rounds",
    "acceptance_met",
    "below_slice_budget",
    "slices_ready_unspawned",
    "trigger_needs_merge",
    "trigger_just_merged",
    "trigger_is_merge_resolve",
    "unmerged_maker_ids",
    "resolve_inflight_blocks_all",
    "fanout_enabled",
    "require_plan",
    "wave_plan_ready",
    "retry_count",
    "pending_or_active_count",
    "trigger_findings",
]


def test_as_dict_keeps_legacy_prompt_order() -> None:
    """as_dict renders in field order — the legacy literal's byte shape."""
    facts = StructuralFacts(job_id="J1")
    assert list(facts.as_dict()) == _LEGACY_KEY_ORDER
    assert facts.as_dict()["job_id"] == "J1"


def test_facts_are_frozen() -> None:
    facts = StructuralFacts(job_id="J1")
    with pytest.raises(dataclasses.FrozenInstanceError):
        facts.job_id = "J2"  # type: ignore[misc]


def test_defaults_match_legacy_get_fallbacks() -> None:
    """Field defaults equal the old `.get(key, fallback)` fallbacks."""
    facts = StructuralFacts()
    assert (
        facts.below_slice_budget is True
    )  # was get(below_slice_budget, get(wave_below_max, True))
    assert facts.max_feedback_rounds == 8
    assert facts.wave_plan_ready is False
    assert facts.acceptance_met is False
    assert facts.all_commit_terminal is True
    assert facts.all_review_terminal is True
    assert facts.all_qa_terminal is True
    assert facts.pending_or_active_count == 0
    assert facts.implementation_goal_ids == []
    assert facts.unmerged_maker_ids == []


def test_short_circuit_reads_contract_object() -> None:
    facts = StructuralFacts(job_id="J1", all_architecture_terminal=True)
    result = _structural_short_circuit(
        condition_name="architecture_ready",
        event="dag_idle",
        trigger_tags=[],
        structural=facts,
    )
    assert result is not None and result.matched is True
    assert "architecture_done=True" in result.reasoning
    assert "require_plan=False" in result.reasoning


def test_resolver_registry_covers_all_structural_conditions() -> None:
    """A silent typo in a condition name would drop it to the LLM path."""
    assert set(_STRUCTURAL_RESOLVERS) == {
        "architecture_ready",
        "slices_ready_to_spawn",
        "maker_needs_merge",
        "maker_merged",
        "wave_makers_done",
        "needs_commit",
        "ready_for_next_wave",
        "ready_to_plan",
        "ready_to_fix",
        "scouts_done",
        "needs_review",
        "needs_check",
        "needs_qa",
        "branch_is_stuck",
        "architecture_failed",
        "needs_feedback",
        "needs_human",
        "checker_failed_recoverable",
        "job_complete",
    }


def test_unknown_condition_falls_through_to_llm() -> None:
    assert (
        _structural_short_circuit(
            condition_name="custom_condition",
            event="dag_idle",
            trigger_tags=[],
            structural=StructuralFacts(job_id="J1"),
        )
        is None
    )


@pytest.mark.asyncio
async def test_evaluate_rejects_raw_dict_facts() -> None:
    """A dict in extras['structural'] fails loud instead of being ignored."""
    from soothe.rails.guards import GuardContext

    evaluator = LLMGuardEvaluator(model=object())
    ctx = GuardContext(
        job_id="J1",
        event="dag_idle",
        goal_id=None,
        condition_name="job_complete",
        condition_text="",
        goal_summary="",
        sibling_statuses={},
        tags_by_goal={},
        extras={"structural": {"job_id": "J1"}},
    )
    with pytest.raises(TypeError):
        await evaluator.evaluate(ctx)


@pytest.mark.asyncio
async def test_evaluate_without_extras_uses_default_facts() -> None:
    """Absent facts behave like the legacy empty dict (defaults everywhere)."""
    from soothe.rails.guards import GuardContext

    evaluator = LLMGuardEvaluator(model=object())
    ctx = GuardContext(
        job_id="J1",
        event="dag_idle",
        goal_id=None,
        condition_name="job_complete",
        condition_text="",
        goal_summary="",
        sibling_statuses={},
        tags_by_goal={},
        extras=None,
    )
    result = await evaluator.evaluate(ctx)
    assert result.matched is True  # pending==0, no qa/review goals
