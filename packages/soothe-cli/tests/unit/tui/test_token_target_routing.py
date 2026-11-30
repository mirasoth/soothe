"""Token usage routing to step cards (and intake-only orphan SubAgent cards).

Also covers parallel-wave step attribution: reasoning/step-text resolution
through the step id stamped on message metadata.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from soothe_cli.runtime.state.step_router import StepTaskRouter
from soothe_cli.tui.textual_adapter import (
    TextualUIAdapter,
    _register_execute_namespace_binding,
    _resolve_step_card_for_scoped_text,
    _resolve_token_target_card,
    _step_card_from_message_metadata,
)
from soothe_cli.tui.widgets.messages import CognitionStepMessage


def _make_adapter() -> TextualUIAdapter:
    return TextualUIAdapter(
        mount_message=lambda _w: None,
        update_status=lambda _s: None,
    )


def test_resolve_token_target_card_routes_execute_namespace_to_step() -> None:
    adapter = _make_adapter()
    router = StepTaskRouter()
    step = CognitionStepMessage("ABC-01", "Main step", id="step-main")
    ns_key = ("execute:run-1",)
    adapter._step_by_namespace[ns_key] = step
    router.on_step_started("ABC-01")

    assert _resolve_token_target_card(adapter, router, ns_key) is step


def test_resolve_token_target_card_routes_subgraph_to_parent_step() -> None:
    adapter = _make_adapter()
    router = StepTaskRouter()
    step = CognitionStepMessage("YKF-01", "Parent step", id="step-parent")
    adapter._current_step_messages["YKF-01"] = step
    ns_key = ("tools:explore",)
    adapter._step_by_namespace[ns_key] = step
    router.on_step_started("YKF-01")
    router.register_task_spawn("YKF_01:s:task:0", "deep_research", step_id="YKF-01")
    router.on_subgraph_namespace(ns_key)
    router.try_route_subgraph_tool(
        ns_key=ns_key,
        lookup_id="YKF_01:t0:grep:0",
        display_key="YKF_01:t0:grep:0",
        tool_name="grep",
        args={"pattern": "x"},
        step_cards={"YKF-01": step},
        tool_to_step={},
        tool_display_by_call_id={},
    )

    target = _resolve_token_target_card(adapter, router, ns_key)
    assert target is step


def test_step_card_receives_subgraph_token_stream() -> None:
    """Subgraph namespaces accumulate tokens on the parent step card."""
    adapter = _make_adapter()
    router = StepTaskRouter()
    step = CognitionStepMessage("YKF-01", "Parent step", id="step-parent")
    adapter._current_step_messages["YKF-01"] = step
    ns_key = ("tools:explore",)
    adapter._step_by_namespace[ns_key] = step
    router.on_step_started("YKF-01")
    router.register_task_spawn("YKF_01:s:task:0", "deep_research", step_id="YKF-01")
    router.on_subgraph_namespace(ns_key)
    router.try_route_subgraph_tool(
        ns_key=ns_key,
        lookup_id="YKF_01:t0:grep:0",
        display_key="YKF_01:t0:grep:0",
        tool_name="grep",
        args={"pattern": "x"},
        step_cards={"YKF-01": step},
        tool_to_step={},
        tool_display_by_call_id={},
    )

    target = _resolve_token_target_card(adapter, router, ns_key)
    assert target is step


def test_resolve_token_target_card_falls_back_to_single_active_step() -> None:
    """Execute namespace not in _step_by_namespace falls back to the sole active step."""
    adapter = _make_adapter()
    router = StepTaskRouter()
    step = CognitionStepMessage("ABC-01", "Main step", id="step-main")
    adapter._current_step_messages["ABC-01"] = step
    router.on_step_started("ABC-01")
    # Note: _step_by_namespace is NOT populated for ("execute:run-1",)
    # (simulating the real-world namespace mismatch where step_started
    #  registers under () but messages arrive under execute:UUID)
    ns_key = ("execute:run-1",)

    target = _resolve_token_target_card(adapter, router, ns_key)
    assert target is step


def test_resolve_token_target_card_returns_none_for_unbound_parallel_wave() -> None:
    """Parallel wave with multiple active steps and no binding resolves to None.

    This is the orphan-usage fallback path: the caller must route the usage
    chunk to the goal tree's ``record_goal_token_usage`` accumulator so no
    chunk is silently dropped (see textual_adapter stream handler).
    """
    from soothe_cli.tui.widgets.messages.cognition_goal_tree import (
        CognitionGoalTreeMessage,
    )

    adapter = _make_adapter()
    router = StepTaskRouter()
    # Two active steps => single-active fallback cannot disambiguate.
    step_a = CognitionStepMessage("ABC-01", "Step A", id="step-a")
    step_b = CognitionStepMessage("ABC-02", "Step B", id="step-b")
    adapter._current_step_messages["ABC-01"] = step_a
    adapter._current_step_messages["ABC-02"] = step_b
    router.on_step_started("ABC-01")
    router.on_step_started("ABC-02")
    # Unbound parallel branch namespace; no tool_calls on the message to infer.
    ns_key = ("execute:run-1", "1")
    tree = CognitionGoalTreeMessage(goal="Ship", id="gt-orphan")
    adapter._goal_tree_message = tree

    target = _resolve_token_target_card(adapter, router, ns_key)
    assert target is None

    # Simulate the adapter fallback: orphan chunk routed to the goal tree.
    tree.record_goal_token_usage(2200, 450)
    assert tree.goal_token_totals() == (2200, 450)
    assert "↑2.2K" in tree.goal_token_suffix()
    assert "↓450" in tree.goal_token_suffix()


def test_resolve_token_target_card_extracts_step_id_from_message_tool_calls() -> None:
    """When multiple steps are active, resolve via tool_call_id in the message."""
    adapter = _make_adapter()
    router = StepTaskRouter()
    step_a = CognitionStepMessage("ABC-01", "Step A", id="step-a")
    step_b = CognitionStepMessage("ABC-02", "Step B", id="step-b")
    adapter._current_step_messages["ABC-01"] = step_a
    adapter._current_step_messages["ABC-02"] = step_b
    router.on_step_started("ABC-01")
    router.on_step_started("ABC-02")
    # Both active, namespace not registered
    ns_key = ("execute:run-a",)

    # Message with a tool_call carrying a unified id that encodes step ABC-01
    message = MagicMock()
    message.tool_calls = [{"id": "ABC_01:s:grep:0", "name": "grep"}]

    target = _resolve_token_target_card(adapter, router, ns_key, message=message)
    assert target is step_a
    assert target is not step_b


def test_register_execute_namespace_binding_resolves_parallel_token_routing() -> None:
    """Binding an execute namespace lets token routing find the right step card."""
    adapter = _make_adapter()
    router = StepTaskRouter()
    step_a = CognitionStepMessage("ABC-01", "Step A", id="step-a")
    step_b = CognitionStepMessage("ABC-02", "Step B", id="step-b")
    adapter._current_step_messages["ABC-01"] = step_a
    adapter._current_step_messages["ABC-02"] = step_b
    router.on_step_started("ABC-01")
    router.on_step_started("ABC-02")

    ns_a = ("execute:run-a",)
    _register_execute_namespace_binding(adapter, router, ns_a, step_id="ABC-01")

    # Token chunk arrives under the execute namespace — should find step_a
    target = _resolve_token_target_card(adapter, router, ns_a)
    assert target is step_a
    assert target is not step_b


# --- Parallel-wave step attribution via stamped message metadata -------------
# Wave steps stream as direct top-level CoreAgent streams, so every LLM chunk
# arrives under the root namespace `()`; the executor stamps the owning step id
# onto the metadata pair element. Reasoning/step-text routing resolves through
# the stamp first because the root-namespace binding points at whichever step
# started last.


def test_step_card_from_message_metadata_routes_stamped_step() -> None:
    """A stamped step id resolves to its own card even when root ns points elsewhere."""
    adapter = _make_adapter()
    step_a = CognitionStepMessage("ABC-01", "Step A", id="step-a")
    step_b = CognitionStepMessage("ABC-02", "Step B", id="step-b")
    adapter._current_step_messages["ABC-01"] = step_a
    adapter._current_step_messages["ABC-02"] = step_b
    # STEP_STARTED overwrites the root binding — the last-started step owns it.
    adapter._step_by_namespace[()] = step_b

    target = _step_card_from_message_metadata(adapter, {"step_id": "ABC-01"})
    assert target is step_a
    assert target is not step_b

    # Wire variant (dash/underscore) of the stamped id also resolves.
    wire_target = _step_card_from_message_metadata(adapter, {"step_id": "ABC_02"})
    assert wire_target is step_b


def test_step_card_from_message_metadata_requires_usable_stamp() -> None:
    """Non-dict metadata or a blank stamp resolves to None."""
    adapter = _make_adapter()
    step_a = CognitionStepMessage("ABC-01", "Step A", id="step-a")
    adapter._current_step_messages["ABC-01"] = step_a

    assert _step_card_from_message_metadata(adapter, None) is None
    assert _step_card_from_message_metadata(adapter, {}) is None
    assert _step_card_from_message_metadata(adapter, {"step_id": ""}) is None
    assert _step_card_from_message_metadata(adapter, {"step_id": None}) is None


def test_resolve_step_card_for_scoped_text_prefers_stamp_without_binding() -> None:
    """Stamped resolution must not cache into the shared root namespace key.

    Binding `()` to one wave step's card would misattribute every later
    unstamped chunk to it, recreating the cross-step contamination.
    """
    adapter = _make_adapter()
    router = StepTaskRouter()
    step_a = CognitionStepMessage("ABC-01", "Step A", id="step-a")
    step_b = CognitionStepMessage("ABC-02", "Step B", id="step-b")
    adapter._current_step_messages["ABC-01"] = step_a
    adapter._current_step_messages["ABC-02"] = step_b
    router.on_step_started("ABC-01")
    router.on_step_started("ABC-02")
    adapter._step_by_namespace[()] = step_b

    target = _resolve_step_card_for_scoped_text(
        adapter, router, (), message=None, metadata={"step_id": "ABC-01"}
    )
    assert target is step_a
    # The root binding stays untouched (still the last-started step).
    assert adapter._step_by_namespace[()] is step_b


def test_resolve_step_card_for_scoped_text_unknown_stamp_falls_back() -> None:
    """A stamp naming an unmounted step falls back to the bound namespace."""
    adapter = _make_adapter()
    router = StepTaskRouter()
    step_b = CognitionStepMessage("ABC-02", "Step B", id="step-b")
    adapter._current_step_messages["ABC-02"] = step_b
    router.on_step_started("ABC-02")
    adapter._step_by_namespace[()] = step_b

    target = _resolve_step_card_for_scoped_text(
        adapter, router, (), message=None, metadata={"step_id": "ZZZ-99"}
    )
    assert target is step_b
