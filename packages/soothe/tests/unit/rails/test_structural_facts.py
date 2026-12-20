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
    from soothe.rails.builtins_exec import RailJobState

    facts = StructuralFacts()
    assert (
        facts.below_slice_budget is True
    )  # was get(below_slice_budget, get(wave_below_max, True))
    assert facts.max_feedback_rounds == RailJobState.max_feedback_rounds
    assert facts.wave_plan_ready is False
    assert facts.acceptance_met is False
    assert facts.all_commit_terminal is True
    assert facts.all_review_terminal is True
    assert facts.all_qa_terminal is True
    assert facts.pending_or_active_count == 0
    assert facts.implementation_goal_ids == []
    assert facts.unmerged_maker_ids == []


def test_feedback_round_default_has_one_owner() -> None:
    """The gate and the facts read the same declared default."""
    from soothe.rails.budgets import MAX_FEEDBACK_ROUNDS_DEFAULT
    from soothe.rails.builtins_exec import RailJobState

    assert RailJobState.max_feedback_rounds == MAX_FEEDBACK_ROUNDS_DEFAULT
    assert StructuralFacts().max_feedback_rounds == MAX_FEEDBACK_ROUNDS_DEFAULT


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


# One positive and one negative case per registered condition name, so a
# resolver that silently stops matching (or starts matching everything) fails.
_MATCHED_CASES = [
    pytest.param(
        "architecture_ready",
        "dag_idle",
        [],
        {"all_architecture_terminal": True},
        id="architecture_ready",
    ),
    pytest.param(
        "slices_ready_to_spawn",
        "dag_idle",
        [],
        {"all_architecture_terminal": True, "slices_ready_unspawned": True},
        id="slices_ready_to_spawn",
    ),
    pytest.param(
        "maker_needs_merge",
        "goal_completed",
        ["implementation"],
        {"trigger_needs_merge": True},
        id="maker_needs_merge",
    ),
    pytest.param(
        "maker_merged",
        "goal_completed",
        ["implementation"],
        {"trigger_just_merged": True},
        id="maker_merged",
    ),
    pytest.param(
        "wave_makers_done",
        "dag_idle",
        [],
        {"implementation_goal_ids": ["g1"], "all_implementation_completed": True},
        id="wave_makers_done",
    ),
    pytest.param("needs_commit", "goal_completed", ["integrate"], {}, id="needs_commit"),
    pytest.param(
        "ready_for_next_wave",
        "dag_idle",
        [],
        {
            "fanout_enabled": True,
            "all_architecture_terminal": True,
            "slices_ready_unspawned": True,
        },
        id="ready_for_next_wave",
    ),
    pytest.param(
        "ready_to_plan", "dag_idle", [], {"all_exploration_terminal": True}, id="ready_to_plan"
    ),
    pytest.param(
        "ready_to_fix", "dag_idle", [], {"all_exploration_terminal": True}, id="ready_to_fix"
    ),
    pytest.param(
        "scouts_done",
        "dag_idle",
        [],
        {"all_exploration_terminal": True, "implementation_goal_ids": ["g1"]},
        id="scouts_done",
    ),
    pytest.param("needs_review", "goal_completed", ["implementation"], {}, id="needs_review"),
    pytest.param("needs_check", "goal_completed", ["implementation"], {}, id="needs_check"),
    pytest.param("needs_qa", "goal_completed", ["review"], {}, id="needs_qa"),
    pytest.param("branch_is_stuck", "goal_failed", ["maker"], {}, id="branch_is_stuck"),
    pytest.param(
        "architecture_failed", "goal_failed", ["architecture"], {}, id="architecture_failed"
    ),
    pytest.param(
        "needs_feedback",
        "dag_idle",
        [],
        {"fanout_enabled": True, "any_qa_completed": True},
        id="needs_feedback",
    ),
    pytest.param("needs_human", "goal_completed", ["needs_human"], {}, id="needs_human"),
    pytest.param(
        "checker_failed_recoverable",
        "goal_send_back",
        ["review"],
        {},
        id="checker_failed_recoverable",
    ),
    pytest.param("job_complete", "dag_idle", [], {}, id="job_complete"),
]

# `expected` is the resolver's verdict: `False` for a decided no-match, `None`
# when the resolver defers to the LLM path.
_UNMATCHED_CASES = [
    pytest.param(
        "architecture_ready",
        "dag_idle",
        [],
        {"all_architecture_terminal": False},
        False,
        id="architecture_ready",
    ),
    pytest.param(
        "slices_ready_to_spawn",
        "dag_idle",
        [],
        {"all_architecture_terminal": True, "slices_ready_unspawned": False},
        False,
        id="slices_ready_to_spawn",
    ),
    pytest.param("maker_needs_merge", "dag_idle", [], {}, False, id="maker_needs_merge"),
    pytest.param(
        "maker_merged", "goal_completed", ["implementation"], {}, False, id="maker_merged"
    ),
    pytest.param(
        "wave_makers_done",
        "dag_idle",
        [],
        {"implementation_goal_ids": ["g1"], "all_implementation_completed": False},
        False,
        id="wave_makers_done",
    ),
    pytest.param("needs_commit", "dag_idle", [], {}, False, id="needs_commit"),
    pytest.param(
        "ready_for_next_wave",
        "dag_idle",
        [],
        {"all_architecture_terminal": True, "slices_ready_unspawned": True},
        False,
        id="ready_for_next_wave",
    ),
    pytest.param(
        "ready_to_plan",
        "dag_idle",
        [],
        {"all_exploration_terminal": True, "implementation_goal_ids": ["g1"]},
        False,
        id="ready_to_plan",
    ),
    pytest.param(
        "ready_to_fix",
        "dag_idle",
        [],
        {"all_exploration_terminal": True, "implementation_goal_ids": ["g1"]},
        False,
        id="ready_to_fix",
    ),
    pytest.param(
        "scouts_done", "dag_idle", [], {"all_exploration_terminal": False}, False, id="scouts_done"
    ),
    pytest.param("needs_review", "dag_idle", [], {}, False, id="needs_review"),
    pytest.param("needs_check", "dag_idle", [], {}, False, id="needs_check"),
    pytest.param("needs_qa", "dag_idle", [], {}, False, id="needs_qa"),
    pytest.param("branch_is_stuck", "goal_failed", ["planning"], {}, False, id="branch_is_stuck"),
    pytest.param(
        "architecture_failed",
        "goal_failed",
        ["implementation"],
        {},
        False,
        id="architecture_failed",
    ),
    pytest.param(
        "needs_feedback",
        "dag_idle",
        [],
        {"fanout_enabled": True, "any_qa_completed": True, "acceptance_met": True},
        False,
        id="needs_feedback",
    ),
    pytest.param("needs_human", "goal_completed", [], {}, None, id="needs_human"),
    pytest.param(
        "checker_failed_recoverable",
        "goal_send_back",
        ["implementation"],
        {},
        None,
        id="checker_failed_recoverable",
    ),
    pytest.param(
        "job_complete", "dag_idle", [], {"pending_or_active_count": 2}, False, id="job_complete"
    ),
]


@pytest.mark.parametrize(("name", "event", "tags", "facts_kwargs"), _MATCHED_CASES)
def test_resolver_matches_its_positive_case(
    name: str, event: str, tags: list[str], facts_kwargs: dict[str, object]
) -> None:
    result = _structural_short_circuit(
        condition_name=name,
        event=event,
        trigger_tags=tags,
        structural=StructuralFacts(job_id="J1", **facts_kwargs),  # type: ignore[arg-type]
    )

    assert result is not None
    assert result.matched is True


@pytest.mark.parametrize(("name", "event", "tags", "facts_kwargs", "expected"), _UNMATCHED_CASES)
def test_resolver_rejects_its_negative_case(
    name: str,
    event: str,
    tags: list[str],
    facts_kwargs: dict[str, object],
    expected: bool | None,
) -> None:
    result = _structural_short_circuit(
        condition_name=name,
        event=event,
        trigger_tags=tags,
        structural=StructuralFacts(job_id="J1", **facts_kwargs),  # type: ignore[arg-type]
    )

    if expected is None:
        assert result is None
    else:
        assert result is not None
        assert result.matched is False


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
