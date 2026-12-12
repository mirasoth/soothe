"""Plan-review body persistence across a rehydrated clarification turn.

Loop c5a4: a plan review parked by one turn was re-emitted by the next turn
without a plan body. The relay inbox persists only the serialized request, and
the scratch projection that carried `plan_path` / `plan_markdown` is
goal-tagged, so a rehydrated turn whose goal record differs lost the body —
and the client dropped the body-less event, leaving the loop parked with no
decision surface. The body now also rides on the request metadata.
"""

from __future__ import annotations

import types

from soothe.sloop.plans.plan_mode_review import build_plan_mode_review_pending
from soothe.sloop.relay.relay import LoopRelay
from soothe.sloop.stations.sidecars.await_user import _attach_plan_review_payload

_PLAN_PATH = "/ws/.soothe/plans/p.md"
_PLAN_BODY = "# Plan\n\nDo it."


def _build_ctx() -> types.SimpleNamespace:
    scratch = types.SimpleNamespace(
        plan_draft_path=_PLAN_PATH,
        plan_draft_markdown=_PLAN_BODY,
        plan_review_comments=None,
    )
    loop_state = types.SimpleNamespace(
        goal="count one to five",
        thread_id="t1",
        iteration=0,
        workspace="/ws",
    )
    ctx = types.SimpleNamespace(scratch=scratch, loop_state=loop_state, ce=None)

    async def _emit(name, payload):  # noqa: ANN001, ANN202
        return None

    ctx.relay = LoopRelay(loop_id="test", emit=_emit)
    return ctx


def test_pending_request_metadata_carries_the_plan_body() -> None:
    """The enqueued request must carry the body — the inbox persists only it."""
    ctx = _build_ctx()
    update = build_plan_mode_review_pending(ctx)

    inbox = update["relay_state"]["inbox"]
    assert inbox, "the plan review must be enqueued on the relay inbox"
    request = inbox[0]["request"]
    assert request["metadata"]["plan_path"] == _PLAN_PATH
    assert request["metadata"]["plan_markdown"] == _PLAN_BODY


def test_attach_payload_recovers_body_from_request_metadata() -> None:
    """A rehydrated turn with a fresh scratch still emits a full review card."""
    ctx = types.SimpleNamespace(
        scratch=types.SimpleNamespace(plan_draft_path=None, plan_draft_markdown=None)
    )
    pending = {
        "origin_node": "plan_mode_review",
        "metadata": {"plan_path": _PLAN_PATH, "plan_markdown": _PLAN_BODY},
    }
    payload: dict = {}

    _attach_plan_review_payload(payload, ctx, pending)

    assert payload["plan_path"] == _PLAN_PATH
    assert payload["plan_markdown"] == _PLAN_BODY


def test_attach_payload_prefers_live_scratch() -> None:
    """Same-turn scratch wins over the persisted metadata copy."""
    ctx = types.SimpleNamespace(
        scratch=types.SimpleNamespace(
            plan_draft_path="/ws/.soothe/plans/live.md",
            plan_draft_markdown="# Plan\n\nLive.",
        )
    )
    pending = {"metadata": {"plan_path": _PLAN_PATH, "plan_markdown": _PLAN_BODY}}
    payload: dict = {}

    _attach_plan_review_payload(payload, ctx, pending)

    assert payload["plan_path"] == "/ws/.soothe/plans/live.md"
    assert payload["plan_markdown"] == "# Plan\n\nLive."
