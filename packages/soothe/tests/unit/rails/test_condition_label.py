"""_condition_label: `when` clause → (condition name, prompt text) resolution."""

from __future__ import annotations

from soothe.rails.catalog import RailDefinition
from soothe.rails.interpreter import _condition_label


def _rail() -> RailDefinition:
    """Minimal rail with two named conditions."""
    return RailDefinition(
        id="test",
        version="1",
        summary="test rail",
        applies_when="always",
        conditions={"architecture_ready": "All architecture work is terminal", "needs_qa": "QA"},
    )


def test_named_condition_resolves_name_and_text() -> None:
    name, text = _condition_label(_rail(), "architecture_ready")
    assert name == "architecture_ready"
    assert text == "All architecture work is terminal"


def test_dollar_prefix_resolves_name_and_falls_back_to_raw_text() -> None:
    rail = _rail()
    name, text = _condition_label(rail, "$conditions.needs_qa")
    assert name == "needs_qa"
    assert text == "QA"
    unknown_name, unknown_text = _condition_label(rail, "$conditions.missing")
    assert unknown_name == "missing"
    assert unknown_text == "$conditions.missing"


def test_bare_string_without_condition_falls_to_inline_text() -> None:
    name, text = _condition_label(_rail(), "do something when idle")
    assert name is None
    assert text == "do something when idle"


def test_non_string_when_coerces_to_text() -> None:
    name, text = _condition_label(_rail(), {"nl": "plain text"})
    assert name is None
    assert text == "{'nl': 'plain text'}"
