"""Step-failure error classification vs rate-limit detection.

Moved from soothe-nano: these tests exercise the step-failure
classification family, which must not live in nano.
"""

from __future__ import annotations

from soothe_nano.llm.invoke_policy import EnhancedTimeoutError

from soothe.sloop.engine.execute.step_failure import (
    classify_error_severity,
    extract_error_message,
)
from soothe.sloop.stations.execute.execute import _is_rate_limit_error


def test_executor_error_classification_enhanced_timeout() -> None:
    """EnhancedTimeoutError classifies as execution (retryable)."""
    exc = EnhancedTimeoutError(
        timeout_seconds=480,
        retries=2,
        prompt_chars=96000,
        thread_id="test",
    )

    severity = classify_error_severity(exc)
    assert severity == "execution"


def test_executor_error_extraction_enhanced_timeout() -> None:
    """EnhancedTimeoutError metadata surfaces in the extracted message."""
    exc = EnhancedTimeoutError(
        timeout_seconds=480,
        retries=2,
        prompt_chars=96000,
        thread_id="test",
    )

    msg = extract_error_message(exc, "fallback")
    assert "2 retries" in msg
    assert "480s timeout" in msg
    assert "large prompt" in msg
    assert "96,000 chars" in msg


def test_executor_timeout_not_misclassified_as_rate_limit() -> None:
    """TimeoutError with 'llm_rate_limit middleware' text must NOT be rate-limit.

    The TimeoutError message from graph_interrupt.py includes a suggestion to enable
    llm_rate_limit middleware. This 'rate_limit' substring must not trigger
    rate limit detection.
    """
    exc = TimeoutError(
        "LLM stream chunk timeout after 120s - no response received. "
        "Check LLM API connectivity or enable llm_rate_limit middleware for configurable timeouts."
    )

    msg = extract_error_message(exc, "fallback")
    assert msg == "Request timed out", f"Expected 'Request timed out' but got '{msg}'"

    assert _is_rate_limit_error(msg) is False, (
        "Timeout should not be classified as rate limit error"
    )


def test_executor_dispatch_timeout_classified_as_timeout() -> None:
    """DispatchTimeoutError maps to timeout for planner evidence."""
    from soothe.sloop.engine.execute.graph_interrupt import DispatchTimeoutError

    exc = DispatchTimeoutError(300.0, step_id="LIS-04", reason="idle")

    assert classify_error_severity(exc) == "timeout"
    msg = extract_error_message(exc, "fallback")
    assert "stalled" in msg.lower()
    assert "300" in msg
