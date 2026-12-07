"""Context-window occupancy measurement and limit resolution.

Two independent concerns live here:

* **Occupancy** — how many tokens currently occupy a message list's context
  window. Measured from the *last* model hop's reported usage (prompt sent +
  completion produced), because that is the size the next hop must re-send.
  Cumulative per-hop sums are consumption, not occupancy.
* **Limit** — the model's context window. Resolved from the model itself
  (litellm model info) unless the operator pinned
  `agent.loop.context_window_limit` explicitly.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage

    from soothe.config import SootheConfig

logger = logging.getLogger(__name__)

# Per-message structural overhead (role tags + separators) added on the
# estimation path only; providers already count it in reported usage.
_STRUCTURAL_TOKENS_PER_MESSAGE = 3

# Router role whose model carries execute-step context.
_EXECUTE_MODEL_ROLE = "default"


def _ai_usage_tokens(msg: Any) -> int | None:
    """Return prompt + completion tokens reported for one AI message."""
    usage = getattr(msg, "usage_metadata", None)
    if isinstance(usage, dict) and usage:
        prompt = int(usage.get("input_tokens") or 0)
        completion = int(usage.get("output_tokens") or 0)
        if prompt + completion > 0:
            return prompt + completion

    metadata = getattr(msg, "response_metadata", None)
    if isinstance(metadata, dict):
        token_usage = metadata.get("token_usage")
        if isinstance(token_usage, dict) and token_usage:
            prompt = int(token_usage.get("prompt_tokens") or token_usage.get("input_tokens") or 0)
            completion = int(
                token_usage.get("completion_tokens") or token_usage.get("output_tokens") or 0
            )
            if prompt + completion > 0:
                return prompt + completion
    return None


def measure_context_occupancy(
    messages: list[BaseMessage],
    *,
    model: str | None = None,
) -> int:
    """Return the tokens currently occupying the context window of `messages`.

    Actual-first: the last AI hop that reported usage wins, because its prompt
    plus completion is exactly what the next hop re-sends. Stream chunks of one
    generation carry cumulative usage, so the latest message in list order
    overrides earlier ones. Without any reported usage the full message list is
    estimated with the model-aware tokenizer.

    Args:
        messages: Messages held in one context (step stream or checkpoint).
        model: Optional model hint for tokenizer selection on the estimate path.

    Returns:
        Occupied token count; `0` for an empty message list.
    """
    from langchain_core.messages import AIMessage, AIMessageChunk

    if not messages:
        return 0

    for msg in reversed(messages):
        if not isinstance(msg, (AIMessage, AIMessageChunk)):
            continue
        reported = _ai_usage_tokens(msg)
        if reported is not None:
            return reported

    total = 0
    for msg in messages:
        total += _content_tokens(getattr(msg, "content", ""), model=model)
    return total + _STRUCTURAL_TOKENS_PER_MESSAGE * len(messages)


def _content_tokens(content: Any, *, model: str | None) -> int:
    """Count tokens in a message content (string or content-block list)."""
    from soothe_nano.utils.token_counting import count_tokens

    if content is None:
        return 0
    if isinstance(content, str):
        return count_tokens(content, model=model)
    if isinstance(content, list):
        total = 0
        for block in content:
            if isinstance(block, str):
                total += count_tokens(block, model=model)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                total += count_tokens(block["text"], model=model)
            else:
                total += count_tokens(str(block), model=model)
        return total
    return count_tokens(str(content), model=model)


def context_percentage(occupancy_tokens: int, limit_tokens: int) -> float:
    """Return the occupied fraction (0..1) of a context window."""
    if limit_tokens <= 0 or occupancy_tokens <= 0:
        return 0.0
    return min(1.0, occupancy_tokens / limit_tokens)


@lru_cache(maxsize=64)
def _litellm_max_input_tokens(litellm_model: str) -> int | None:
    """Return litellm's `max_input_tokens` for a model, or `None` when unmapped."""
    try:
        import litellm
    except ImportError:  # pragma: no cover - litellm ships with soothe-nano
        logger.debug("litellm unavailable; context window falls back to config")
        return None

    try:
        info = litellm.get_model_info(litellm_model)
    except Exception:
        logger.debug("litellm has no window info for %s", litellm_model)
        return None

    value = info.get("max_input_tokens") if isinstance(info, dict) else None
    if isinstance(value, int) and value > 0:
        return value
    return None


def _dynamic_limits(config: SootheConfig) -> list[int]:
    """Return context windows advertised by the execute-role models."""
    try:
        specs = config.resolve_model_specs(_EXECUTE_MODEL_ROLE)
    except Exception:
        logger.debug("model spec resolution failed; using configured window", exc_info=True)
        return []

    registry = getattr(getattr(config, "llm_factory", None), "registry", None)
    limits: list[int] = []
    for spec in specs:
        litellm_model = spec
        if registry is not None and isinstance(spec, str) and ":" in spec:
            provider_name, model_name = spec.split(":", 1)
            try:
                litellm_model = registry.resolve(provider_name, model_name).litellm_model
            except Exception:
                logger.debug("provider resolution failed for %s", spec, exc_info=True)
        if not isinstance(litellm_model, str):
            continue
        limit = _litellm_max_input_tokens(litellm_model)
        if limit is not None:
            limits.append(limit)
    return limits


def resolve_context_window_limit(config: SootheConfig | None) -> int:
    """Return the context-window token limit used for percentage math.

    An explicitly configured `agent.loop.context_window_limit` wins; otherwise
    the smallest window advertised by the execute-role models is used, falling
    back to the configured value when no model advertises one.

    Args:
        config: Resolved Soothe config, or `None` for the documented default.

    Returns:
        Context window in tokens.
    """
    if config is None:
        return 200_000

    loop = config.agent.loop
    configured = int(loop.context_window_limit)
    try:
        explicit = "context_window_limit" in loop.model_fields_set
    except AttributeError:
        explicit = True
    if explicit:
        return configured

    limits = _dynamic_limits(config)
    if limits:
        return min(limits)
    return configured


__all__ = [
    "context_percentage",
    "measure_context_occupancy",
    "resolve_context_window_limit",
]
