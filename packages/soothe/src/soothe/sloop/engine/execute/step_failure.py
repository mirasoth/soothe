"""Step-failure classification, signatures, and error text extraction.

Single home for the failure-mode family used by the execute step collector
and the parallel wave consumer. Severity classification lives here so
`StepExecutionRecord.error_type` has exactly one classifier; the
recoverable-network predicates stay in `sloop/utils/network_errors.py`
(their existing home) and are imported, not duplicated.
"""

from __future__ import annotations

import logging
from typing import Any

from soothe_nano.utils.text_preview import preview_first

from soothe.sloop.utils.network_errors import (
    format_transient_error,
    is_transient_error,
)

logger = logging.getLogger(__name__)


def classify_error_severity(exc: Exception) -> str:
    """Classify error severity using structured SDK error codes.

    Determines whether an error is fatal (non-retryable) or retryable
    by checking SDK-specific attributes rather than keyword matching.

    Non-retryable errors:
    - LangChain ContextOverflowError (context limit exceeded)
    - HTTP 401 (authentication error)
    - HTTP 403 (permission denied)
    - HTTP 413 (request too large)
    - OpenAI error code "invalid_parameter_error"
    - Any `TypeError` in the exception's cause/context chain (deterministic
      SDK-side crash)

    Retryable errors:
    - EnhancedTimeoutError (timeout with retries exhausted at middleware)

    Args:
        exc: The exception to classify.

    Returns:
        "fatal" for non-retryable errors, "execution" for retryable ones,
        "timeout" for stream-stall timeouts.
    """
    from langchain_core.exceptions import ContextOverflowError
    from soothe_deepagents.middleware.llm_rate_limit import EnhancedTimeoutError

    # Enhanced timeout error - retries exhausted at middleware
    if isinstance(exc, EnhancedTimeoutError):
        # Classified as "execution" (retryable) but retries already attempted
        # Planner can still revise plan based on timeout metadata
        return "execution"

    # / stream stall / tool wall-clock — planner should replan
    from soothe.sloop.engine.execute.graph_interrupt import DispatchTimeoutError

    if isinstance(exc, DispatchTimeoutError):
        return "timeout"

    # LangChain dedicated context limit exception
    if isinstance(exc, ContextOverflowError):
        return "fatal"

    # Deterministic SDK-side crash (e.g. openai httpx2 timeout shim
    # raising `TypeError: isinstance() arg 2 must be a type...` while
    # building the request). A Python type error inside the SDK stack
    # reproduces identically on retry — burning step attempts cannot
    # heal it, so classify as fatal and surface the crash to the planner.
    probe: BaseException | None = exc
    seen: set[int] = set()
    while probe is not None and id(probe) not in seen:
        seen.add(id(probe))
        if isinstance(probe, TypeError):
            return "fatal"
        probe = probe.__cause__ or probe.__context__

    # Check status_code attribute (OpenAI/Anthropic APIStatusError)
    status_code = getattr(exc, "status_code", None)
    if status_code in (401, 403, 413):  # Auth/Permission/Too Large
        return "fatal"

    # OpenAI error code attribute
    error_code = getattr(exc, "code", None)
    if error_code == "invalid_parameter_error":
        return "fatal"

    return "execution"


def failure_mode_signature(
    *,
    step_error: str | None,
    step_error_type: str | None,
    tool_call_count: int,
    had_recoverable_tool_errors: bool,
    outcome: dict[str, Any] | None = None,
) -> str:
    """Coarse failure-mode signature for a dispatch.

    Same signature across dispatches → deterministic stall → guided
    retry before tripping. Different signature → model is trying new
    approaches → budget resets.
    """
    if outcome and isinstance(outcome, dict):
        wd = outcome.get("watchdog")
        if isinstance(wd, dict) and wd.get("type"):
            return f"watchdog:{wd['type']}"
    if step_error_type == "fatal":
        return f"fatal:{(step_error or '')[:80]}"
    if step_error_type == "tool":
        return f"tool:{(step_error or '')[:80]}"
    if had_recoverable_tool_errors and tool_call_count > 0:
        # Partial progress with recoverable tool errors — bucket by
        # the error message so repeated blocks collapse to one signature.
        return f"recoverable:{(step_error or '')[:80]}"
    if tool_call_count == 0:
        return "empty"
    return f"execution:{(step_error or step_error_type or '')[:80]}"


def extract_error_message(exc: Exception, fallback: str) -> str:
    """Extract a meaningful error message from an exception.

    Args:
        exc: The exception to extract from
        fallback: Fallback message if no specific info found

    Returns:
        Meaningful error message string
    """
    from soothe_deepagents.middleware.llm_rate_limit import EnhancedTimeoutError

    from soothe.sloop.engine.execute.graph_interrupt import DispatchTimeoutError

    if isinstance(exc, DispatchTimeoutError):
        return (
            f"CoreAgent stream stalled for {exc.timeout_seconds:.0f}s without "
            f"graph chunks after exhausting all dispatch retries. This is "
            f"typically a transient provider/network stall. The step can be "
            f"re-dispatched to resume from the LangGraph checkpoint."
        )

    if is_transient_error(exc):
        return format_transient_error(exc)

    # Enhanced timeout error with metadata
    if isinstance(exc, EnhancedTimeoutError):
        parts = [
            f"Request timed out after {exc.retries} retries",
            f"({exc.timeout_seconds}s timeout)",
        ]
        if exc.prompt_chars > 50000:
            parts.append(f"- large prompt ({exc.prompt_chars:,} chars)")

        return " ".join(parts)

    error_str = str(exc)

    # Check for OpenAIBadRequestError with context length issues
    if "invalid_parameter_error" in error_str or "Range of input length should be" in error_str:
        return "Input exceeded model context limit (too large)"

    # Check for plain TimeoutError when LLM middleware is disabled.
    # Check for timeout BEFORE rate_limit check to avoid false positives.
    # TimeoutError messages may contain "llm_rate_limit middleware" suggestion text
    # which would incorrectly trigger the rate_limit detection below.
    if "timeout" in error_str.lower():
        return "Request timed out"

    # Check for rate limiting (specific patterns, not middleware names)
    # Use "rate limit" (with space) or "429" to avoid matching "llm_rate_limit"
    if "rate limit" in error_str.lower() or "429" in error_str or "throttling" in error_str.lower():
        return "Rate limited - too many requests"

    # Check for authentication/permission errors
    if "401" in error_str or "403" in error_str or "permission" in error_str.lower():
        return "Permission/authentication error"

    # Check for connection errors
    if "connection" in error_str.lower() or "network" in error_str.lower():
        return "Network/connection error"

    # For other errors, try to extract the error type but keep it concise
    exc_type = type(exc).__name__
    if exc_type != "Exception":
        # Include exception type but truncate long messages
        return f"{exc_type}: {preview_first(error_str, 200)}"

    return fallback
