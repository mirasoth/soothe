"""Executor error-severity classification for deterministic SDK crashes (IG-SLP-016).

A ``TypeError`` anywhere in the exception chain is a Python-side crash inside
the SDK stack (measured: openai ``_httpx2.normalize_httpx_timeout`` raising
``isinstance() arg 2 must be a type...`` wrapped by litellm into an
``InternalServerError``). Retrying the identical call reproduces the crash,
so the executor must classify it fatal instead of burning step attempts.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from soothe.coreagent import SootheNanoAgent as CoreAgent
from soothe.sloop.engine.execute.executor import Executor


def _executor() -> Executor:
    return Executor(core_agent=MagicMock(spec=CoreAgent), max_parallel_steps=16)


def test_type_error_direct_is_fatal() -> None:
    """A bare TypeError is a deterministic SDK crash — not retryable."""
    assert _executor()._classify_error_severity(TypeError("boom")) == "fatal"


def test_type_error_via_cause_chain_is_fatal() -> None:
    """litellm wraps the SDK TypeError via ``raise ... from`` (``__cause__``)."""
    try:
        try:
            raise TypeError("isinstance() arg 2 must be a type, a tuple of types, or a union")
        except TypeError as inner:
            raise RuntimeError("InternalServerError: OpenAIException") from inner
    except RuntimeError as exc:
        assert _executor()._classify_error_severity(exc) == "fatal"
    else:  # pragma: no cover — the raise above always fires
        raise AssertionError("expected RuntimeError")


def test_type_error_via_context_chain_is_fatal() -> None:
    """Implicit chaining (``during handling ...``) via ``__context__`` too."""
    try:
        try:
            raise TypeError("arg 2 must be a type")
        except TypeError:
            raise RuntimeError("InternalServerError")
    except RuntimeError as exc:
        assert exc.__cause__ is None  # implicit chain
        assert _executor()._classify_error_severity(exc) == "fatal"


def test_runtime_error_without_type_error_is_retryable() -> None:
    """A generic InternalServerError without a TypeError stays retryable."""
    assert _executor()._classify_error_severity(RuntimeError("InternalServerError")) == (
        "execution"
    )


def test_status_code_fatal_unchanged() -> None:
    """Auth/permission/size classifications are untouched by the chain walk."""

    class _ApiError(Exception):
        status_code = 401

    assert _executor()._classify_error_severity(_ApiError()) == "fatal"
