"""A fresh (non-resume) turn must not inherit the previous turn's relay inbox.

Loop c5a4: a queued organic input started a new turn right after a plan review
parked the previous goal. `node_execute` re-hydrated the stale inbox entry (the
goal-record filter did not catch it because the new turn reused the same goal
record), so `route_after_execute` routed straight back into
`await_clarification` and re-parked the loop — the plan review was re-emitted
forever and no answer was ever consumed.

Answers are delivered through `Command(resume=...)` / the orphan `goto` path,
neither of which re-enters `enter_loop`, so clearing the channel there is safe.
"""

from __future__ import annotations

import types

import pytest

from soothe.sloop.stations.preprocess.enter_loop import node_init_or_resume


def _ctx(*, preferred_subagent: str | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        loop_state=types.SimpleNamespace(routing_classification=None),
        preferred_subagent=preferred_subagent,
        interaction_mode=None,
    )


@pytest.mark.asyncio
async def test_enter_loop_clears_stale_relay_state() -> None:
    state = {
        "relay_state": {
            "inbox": [{"request": {"origin_node": "plan_mode_review"}}],
            "answers": [],
            "active_origin": "plan_mode_review",
        }
    }

    out = await node_init_or_resume(_ctx(), state)

    assert out["relay_state"] == {}, "a fresh turn must not inherit parked clarifications"


@pytest.mark.asyncio
async def test_enter_loop_still_routes_and_reports_mode() -> None:
    ctx = _ctx()
    ctx.interaction_mode = "plan"

    out = await node_init_or_resume(ctx, {})

    assert out["intent_route"] == "continue_loop"
    assert out["interaction_mode"] == "plan"
    assert out["relay_state"] == {}
