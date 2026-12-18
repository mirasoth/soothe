"""_spawn_annotated: the single create_goal + annotate_goal pair (B3 P2).

Every builtin spawn verb previously spelled the pair out (18 sites). This
pins the shared contract: decomposition-source child, kwargs passed through,
annotation landed in rail state and mirrored onto the CE goal.
"""

from __future__ import annotations

import pytest

from soothe.context.engine import ContextEngine
from soothe.rails.builtins_exec import RailBuiltinExecutor, RailJobState


@pytest.mark.asyncio
async def test_spawn_annotated_creates_and_tags() -> None:
    ce = ContextEngine()
    root = await ce.create_goal("root job", source="user")
    executor = RailBuiltinExecutor(ce)
    await executor.bind_job(
        RailJobState(job_id=root.id, rail_id="greenfield", rail_version="1")
    )

    goal = await executor._spawn_annotated(
        "implement the api slice",
        root.id,
        tags=["implementation", "maker"],
        role="maker",
        priority=75,
        branch_id="job/x/api",
        depends_on=["dep-1"],
        informs=["inf-1"],
        workspace="/tmp/ws",
        intake_scope="minimal",
    )

    assert goal.parent_id == root.id
    assert goal.source == "decomposition"
    assert goal.priority == 75
    assert goal.depends_on == ["dep-1"]
    assert goal.informs == ["inf-1"]
    assert goal.workspace == "/tmp/ws"
    assert goal.intake_scope == "minimal"
    assert goal.rail_id == "greenfield"

    state = await executor.job_state(root.id)
    assert state is not None
    ann = state.annotations[goal.id]
    assert ann.tags == ["implementation", "maker"]
    assert ann.role == "maker"
    assert ann.branch_id == "job/x/api"

    # Mirrored onto the CE goal by _sync_goal_fields.
    assert goal.rail_tags == ["implementation", "maker"]
    assert goal.role == "maker"
    assert goal.branch_id == "job/x/api"


@pytest.mark.asyncio
async def test_spawn_annotated_branch_status_conflict() -> None:
    ce = ContextEngine()
    root = await ce.create_goal("root job", source="user")
    executor = RailBuiltinExecutor(ce)
    await executor.bind_job(
        RailJobState(job_id=root.id, rail_id="greenfield", rail_version="1")
    )

    goal = await executor._spawn_annotated(
        "resolve merge conflicts",
        root.id,
        tags=["resolve", "merge"],
        role="resolver",
        priority=85,
        branch_id="job/x/api",
        branch_status="conflict",
    )

    state = await executor.job_state(root.id)
    assert state is not None
    ann = state.annotations[goal.id]
    assert ann.branch_status == "conflict"
    # merged/conflict stay on annotations only — not mirrored to the goal.
    assert goal.branch_status != "conflict"
