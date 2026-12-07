"""Tests for context-window occupancy measurement and limit resolution."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage

from soothe.config import SootheConfig
from soothe.sloop.utils.context_window import (
    context_percentage,
    measure_context_occupancy,
    resolve_context_window_limit,
)


def test_empty_messages_have_zero_occupancy() -> None:
    assert measure_context_occupancy([]) == 0


def test_last_reported_hop_wins_over_cumulative_sum() -> None:
    """Occupancy is the size the next hop re-sends, not summed per-hop usage."""
    messages = [
        HumanMessage(content="x" * 100_000),
        AIMessage(
            content="a",
            usage_metadata={"input_tokens": 8000, "output_tokens": 100, "total_tokens": 8100},
        ),
        AIMessage(
            content="b",
            usage_metadata={"input_tokens": 8100, "output_tokens": 360, "total_tokens": 8460},
        ),
    ]
    assert measure_context_occupancy(messages) == 8460


def test_response_metadata_token_usage_is_used_when_usage_metadata_absent() -> None:
    messages = [
        AIMessage(
            content="done",
            response_metadata={"token_usage": {"prompt_tokens": 500, "completion_tokens": 25}},
        )
    ]
    assert measure_context_occupancy(messages) == 525


def test_estimate_path_counts_prompt_and_response() -> None:
    """Without reported usage the whole message list is estimated."""
    from soothe_nano.utils.token_counting import count_tokens

    messages = [HumanMessage(content="prompt " * 200), AIMessage(content="response " * 200)]
    occupancy = measure_context_occupancy(messages)

    output_only = count_tokens("response " * 200)
    assert occupancy > output_only


def test_percentage_saturates_and_guards_non_positive_inputs() -> None:
    assert context_percentage(50_000, 200_000) == 0.25
    assert context_percentage(400_000, 200_000) == 1.0
    assert context_percentage(0, 200_000) == 0.0
    assert context_percentage(1000, 0) == 0.0


def test_explicit_config_limit_wins_over_model_window() -> None:
    config = SootheConfig.model_validate({"agent": {"loop": {"context_window_limit": 123_456}}})
    assert resolve_context_window_limit(config) == 123_456


def test_limit_falls_back_to_configured_default_without_config() -> None:
    assert resolve_context_window_limit(None) == 200_000


def test_limit_resolves_from_model_when_not_explicitly_configured() -> None:
    """An unpinned limit follows the execute-role model's advertised window."""
    config = SootheConfig()
    assert "context_window_limit" not in config.agent.loop.model_fields_set

    from soothe.sloop.utils.context_window import _dynamic_limits

    limits = _dynamic_limits(config)
    if not limits:
        # Model not mapped by litellm: documented fallback to configured value.
        assert resolve_context_window_limit(config) == config.agent.loop.context_window_limit
    else:
        assert resolve_context_window_limit(config) == min(limits)
