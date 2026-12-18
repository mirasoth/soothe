"""Shared classifier construction (nano-configured, swappable backend).

Every calibrated classifier decision in Soothe resolves its endpoint the same
way: nano's `providers` (a `provider_type: typesafe` entry) / `classifier`
config. Questions are bound per-request via `ClassifierRequest`, so each
decision owns its own question set — this module owns the shared resolution
and gating.

Current consumers of `build_classifier` (all use `Choice` for OOD detection):

- PCE boundary pass (`typesafe_pce.py`) — coverage signal kinds
- Eval coverage decision (`typesafe_eval_decision.py`) — coverage audit gate
- Report validation (`report_validation_typesafe.py`) — synthesis report check
- Scenario classification (`scenario_typesafe.py`) — synthesis style selection
- Decompose finish/split (`decompose_typesafe.py`) — tool-surface narrowing
- Rail auto-pick (`rail_typesafe.py`) — LoopRail selection

The veritas decision fast path (`subagents/veritas/decision_model.py`) builds
its own `TypeSafeClassifier` directly with a Jev-first-then-LLM circuit
breaker; it is not routed through `build_classifier`.

Two invariants hold for every consumer:

- **Distribution-shift gate.** `Noul` answers expose only a probability (no
  confidence), so decisions that must survive out-of-distribution input use
  `Choice`, which returns a label, a distribution, and a confidence score.
  `verdict_trusted` rejects low-confidence and near-tie verdicts.
- **Unavailable degrades, never blocks.** When the TypeSafe backend cannot be
  built, `build_classifier` falls back to an `LLMChoiceClassifier` backed by
  the `fast` model role (see). If the fallback is disabled or the
  fast model cannot be resolved, it returns `None` so the caller degrades to
  its fail-safe default instead of blocking.

A module-level **circuit breaker** stops redundant HTTP round-trips when the
TypeSafe hosted endpoint returns a permanent failure (401, 403, 404, 410,
451). Once tripped, `build_classifier` returns `None` immediately for the
remainder of the process — every consumer falls back to its fail-safe default
without hitting the endpoint. This mirrors the per-instance circuit breaker
in `veritas/decision_model.py` (loop a47a: 75 redundant 451 round-trips) and
extends it to all six non-veritas consumers (loop fc4b: repeated 451
round-trips across decision points in one goal).
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# One-shot WARNING when the LLM fast-model fallback engages, so a TypeSafe
# outage is discoverable rather than silently degrading every decision.
_llm_fallback_warned: bool = False

# Circuit breaker: once a permanent HTTP failure is observed, short-circuit
# all subsequent build_classifier() calls so the endpoint is not retried per
# decision (loop a47a/fc4b: redundant 451 round-trips across consumers).
_circuit_tripped: bool = False
_circuit_reason: str | None = None

# HTTP statuses that indicate a permanently unavailable backend (legal block,
# auth failure, gone resource). On any of these the circuit trips.
_PERMANENT_HTTP_STATUSES = frozenset({401, 403, 404, 410, 451})

_STATUS_RE = re.compile(r"\b([1-5]\d{2})\b")


def _extract_http_status(exc: Exception) -> int | None:
    """Best-effort HTTP status code from a transport/HTTP exception.

    Checks structured attributes (``response.status_code``, ``status_code``)
    before falling back to a regex on the message. Returns ``None`` when no
    status can be determined.
    """
    response = getattr(exc, "response", None)
    if response is not None:
        status = getattr(response, "status_code", None)
        if isinstance(status, int):
            return status
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    match = _STATUS_RE.search(str(exc))
    if match is not None:
        return int(match.group(1))
    return None


class _CircuitBreakerClassifier:
    """Transparent wrapper that trips the module-level circuit on permanent HTTP failures.

    Delegates ``invoke``/``ainvoke``/``batch``/``abatch`` to the wrapped
    classifier. When a permanent HTTP failure (401, 403, 404, 410, 451) is
    observed, the module-level circuit is tripped so subsequent
    ``build_classifier()`` calls return ``None`` immediately — the endpoint
    is not retried per decision.
    """

    def __init__(self, classifier: Any) -> None:
        self._classifier = classifier

    def _check_circuit(self) -> None:
        if _circuit_tripped:
            raise RuntimeError(f"classifier circuit-open: {_circuit_reason}")

    def _maybe_trip(self, exc: Exception) -> None:
        global _circuit_tripped, _circuit_reason
        status = _extract_http_status(exc)
        if status in _PERMANENT_HTTP_STATUSES:
            _circuit_tripped = True
            _circuit_reason = f"HTTP {status}"
            logger.warning(
                "[classifier] backend permanently unavailable "
                "(HTTP %s); circuit tripped — subsequent calls return None",
                status,
            )

    def _guarded(self, fn_name: str, *args: Any, **kwargs: Any) -> Any:
        """Run one classifier call through the circuit breaker.

        Single check→call→trip wrapper for every delegate method (the four
        invoke/ainvoke/batch/abatch bodies previously repeated it verbatim).
        """
        self._check_circuit()
        try:
            return getattr(self._classifier, fn_name)(*args, **kwargs)
        except Exception as exc:
            self._maybe_trip(exc)
            raise

    async def _guarded_async(self, fn_name: str, *args: Any, **kwargs: Any) -> Any:
        """Async variant — the await must sit inside the guard's try block."""
        self._check_circuit()
        try:
            return await getattr(self._classifier, fn_name)(*args, **kwargs)
        except Exception as exc:
            self._maybe_trip(exc)
            raise

    def invoke(self, request: Any, **kwargs: Any) -> Any:
        return self._guarded("invoke", request, **kwargs)

    async def ainvoke(self, request: Any, **kwargs: Any) -> Any:
        return await self._guarded_async("ainvoke", request, **kwargs)

    def batch(self, requests: list[Any], **kwargs: Any) -> list[Any]:
        return self._guarded("batch", requests, **kwargs)

    async def abatch(self, requests: list[Any], **kwargs: Any) -> list[Any]:
        return await self._guarded_async("abatch", requests, **kwargs)


def resolve_classifier_provider(soothe_config: Any) -> tuple[str, dict[str, Any]] | None:
    """Resolve nano classifier config into `(provider_type, kwargs)`.

    Args:
        soothe_config: `SootheConfig` exposing `classifier` and
            `classifier_provider_kwargs()`.

    Returns:
        `(provider_type, kwargs)` when the classifier is enabled and its
        provider resolves; `None` when disabled, unconfigured, or unresolvable
        (callers treat `None` as "use the fallback path").
    """
    if soothe_config is None:
        return None
    try:
        cfg = soothe_config.classifier
    except AttributeError:
        return None
    if not cfg.enabled:
        return None

    try:
        resolved = soothe_config.classifier_provider_kwargs()
    except Exception as exc:  # noqa: BLE001 — config resolution must not raise
        logger.warning("[classifier] provider resolution failed: %s", exc)
        return None
    if resolved is None:
        return None

    provider_type, kwargs = resolved
    if provider_type != "typesafe":
        logger.warning("[classifier] unsupported provider_type: %s", provider_type)
        return None
    return provider_type, kwargs


def build_classifier(
    soothe_config: Any,
) -> Any | None:
    """Build a `Choice` classifier for the resolved provider.

    Resolution order:

    1. If the classifier is disabled or the provider unresolvable, return
       ``None`` — the caller degrades to its fail-safe default.
    2. Try a `TypeSafeClassifier`. On success, return it.
    3. On any construction failure (missing `TYPESAFE_API_KEY`, bad endpoint,
       missing dependency), build an `LLMChoiceClassifier` from the ``fast``
       model role and return it. A single WARNING is logged per process so
       the degradation is discoverable.
    4. If the fast model cannot be resolved, return ``None`` — no fallback
       is ever worse than the fail-safe default.

    Args:
        soothe_config: `SootheConfig` providing the classifier provider and
            the ``fast`` model role via ``create_chat_model``.

    Returns:
        A `TypeSafeClassifier` (wrapped in a circuit-breaker proxy) or an
        `LLMChoiceClassifier`, or `None` when the classifier is disabled, the
        circuit is tripped, or both backends are unavailable.
    """
    if _circuit_tripped:
        logger.debug("[classifier] circuit-open (%s); returning None", _circuit_reason)
        return None
    resolved = resolve_classifier_provider(soothe_config)
    if resolved is None:
        return None
    _, kwargs = resolved

    from langchain_typesafe import TypeSafeClassifier

    # The client rejects an empty key; when the provider supplies none, omit
    # the field so it falls back to TYPESAFE_API_KEY (and fails closed to
    # None if that is unset too).
    client_kwargs: dict[str, Any] = {
        "model": kwargs.get("model") or "jev-latest",
        "timeout": kwargs.get("timeout") or 2.0,
    }
    if kwargs.get("base_url"):
        client_kwargs["base_url"] = kwargs["base_url"]
    if kwargs.get("api_key"):
        client_kwargs["api_key"] = kwargs["api_key"]
    try:
        classifier = TypeSafeClassifier(**client_kwargs)
        return _CircuitBreakerClassifier(classifier)
    except Exception as exc:  # noqa: BLE001 — missing dep / bad endpoint / missing key
        logger.warning("[classifier] typesafe backend unavailable: %s", exc)
        return _build_llm_fallback(soothe_config, reason=str(exc))


def _build_llm_fallback(soothe_config: Any, *, reason: str) -> Any | None:
    """Build an `LLMChoiceClassifier` stand-in, or `None` if unresolvable.

    Args:
        soothe_config: `SootheConfig` providing the ``fast`` model role via
            ``create_chat_model``.
        reason: The TypeSafe failure reason, included in the log line.

    Returns:
        An `LLMChoiceClassifier`, or `None` when the fast model cannot be
        resolved (no fallback is ever worse than the fail-safe default).
    """
    try:
        model = soothe_config.create_chat_model("fast")
    except Exception as exc:  # noqa: BLE001 — never block on fallback construction
        logger.warning(
            "[classifier] LLM fallback unavailable (fast model failed: %s); "
            "returning None — decisions will degrade to fail-safe defaults",
            exc,
        )
        return None
    if model is None:
        return None
    global _llm_fallback_warned
    if not _llm_fallback_warned:
        _llm_fallback_warned = True
        logger.warning(
            "[classifier] typesafe unavailable (%s); using LLM fast-model "
            "fallback for Choice decisions",
            reason,
        )
    from soothe.sloop.clarification.llm_classifier import LLMChoiceClassifier

    return LLMChoiceClassifier(model, soothe_config=soothe_config)


def classifier_config(soothe_config: Any) -> Any | None:
    """Return nano's `ClassifierConfig`, or `None` when absent."""
    try:
        return soothe_config.classifier
    except AttributeError:
        return None


def verdict_trusted(cfg: Any, answer: Any) -> tuple[bool, str]:
    """Gate a `Choice` answer for distribution shift and indecision.

    Args:
        cfg: nano `ClassifierConfig` supplying `trusted()` / `decisive()`.
        answer: A `ChoiceAnswer` (or anything exposing `confidence` and
            `probabilities`).

    Returns:
        `(trusted, reason)`. Callers must fall back when `trusted` is False.
    """
    confidence = getattr(answer, "confidence", None)
    probabilities = getattr(answer, "probabilities", None)
    if cfg is not None and not cfg.trusted(confidence):
        return False, f"low confidence (drift guard): {confidence}"
    if cfg is not None and not cfg.decisive(probabilities):
        return False, f"near-tie (indecisive): {probabilities}"
    return True, ""


def reset_circuit_breaker() -> None:
    """Reset the module-level circuit breaker (for tests and daemon restart)."""
    global _circuit_tripped, _circuit_reason
    _circuit_tripped = False
    _circuit_reason = None


__all__ = [
    "build_classifier",
    "classifier_config",
    "reset_circuit_breaker",
    "resolve_classifier_provider",
    "verdict_trusted",
]
