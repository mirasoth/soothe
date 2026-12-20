"""Tests for the configuration health checks."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from soothe.config import ModelProviderConfig, SootheConfig

from soothe_daemon.health.checks.config_check import (
    _check_classifier_backend,
    _check_env_contract_keys,
    _check_provider_references,
)

_CONTRACT_PREFIXES = (
    "SOOTHE_MODEL",
    "SOOTHE_EMBEDDING",
    "SOOTHE_PROVIDER",
    "SOOTHE_PROVIDERS",
    "SOOTHE_ROUTER_PROFILES",
    "SOOTHE_CLASSIFIER",
    "SOOTHE_ALLOW_IMPLICIT_PROVIDER",
    "SOOTHE_ACTIVE_ROUTER_PROFILE",
    "OPENAI_",
    "ANTHROPIC_",
    "TYPESAFE_",
)


@pytest.fixture(autouse=True)
def _clean_contract_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove ambient contract variables so each test starts from zero."""
    for key in list(os.environ):
        if key.startswith(_CONTRACT_PREFIXES):
            monkeypatch.delenv(key, raising=False)


def _stub_config(
    *,
    providers: tuple[str, ...] = ("configured",),
    default: str = "configured:model",
    embedding_model: str = "configured:emb",
    classifier_enabled: bool = False,
    classifier_provider: str = "",
    classifier_kwargs: tuple[str, dict] | None = None,
) -> SimpleNamespace:
    """Minimal config stand-in: config load rejects the specs these checks report."""
    return SimpleNamespace(
        providers=[SimpleNamespace(name=name) for name in providers],
        router=SimpleNamespace(default=default, think="", fast="", image="", ocr=""),
        embedding_model=embedding_model,
        classifier=SimpleNamespace(enabled=classifier_enabled, provider=classifier_provider),
        classifier_provider_kwargs=lambda: classifier_kwargs,
    )


def test_provider_references_error_lists_offenders() -> None:
    result = _check_provider_references(_stub_config(default="ghost:model"))

    assert result.status.value == "error"
    assert "router.default=ghost:model" in (result.details or {}).get("specs", [])
    assert "SOOTHE_ALLOW_IMPLICIT_PROVIDER" in (result.details or {}).get("remediation", "")


def test_provider_references_warns_when_implicit_fallback_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The opt-out is already applied, so doctor must not demand it again."""
    monkeypatch.setenv("SOOTHE_ALLOW_IMPLICIT_PROVIDER", "1")

    result = _check_provider_references(_stub_config(default="ghost:model"))

    assert result.status.value == "warning"
    remediation = (result.details or {}).get("remediation", "")
    assert "set SOOTHE_ALLOW_IMPLICIT_PROVIDER" not in remediation


def test_provider_references_warns_for_unresolved_embedding() -> None:
    result = _check_provider_references(_stub_config(embedding_model="ghost:emb"))

    assert result.status.value == "warning"
    assert "ghost:emb" in result.message


def test_provider_references_ok_for_configured_providers() -> None:
    result = _check_provider_references(_stub_config())

    assert result.status.value == "ok"


def test_provider_references_ok_on_real_config() -> None:
    cfg = SootheConfig(
        providers=[ModelProviderConfig(name="configured", provider_type="openai", api_key="k")],
        router_profiles=[{"name": "default", "router": {"default": "configured:model"}}],
        embedding_profile={"model_role": "configured:emb", "embedding_dims": 768},
    )

    assert _check_provider_references(cfg).status.value == "ok"


def test_provider_references_warns_without_providers() -> None:
    result = _check_provider_references(_stub_config(providers=(), default="ghost:model"))

    assert result.status.value == "warning"
    assert "litellm" in result.message


def test_classifier_backend_disabled_is_ok() -> None:
    result = _check_classifier_backend(_stub_config())

    assert result.status.value == "ok"
    assert "disabled" in result.message.lower()


def test_classifier_backend_warns_when_provider_missing() -> None:
    result = _check_classifier_backend(
        _stub_config(classifier_enabled=True, classifier_provider="typesafe-env")
    )

    assert result.status.value == "warning"
    assert "typesafe-env" in result.message


def test_classifier_backend_ok_with_resolved_provider() -> None:
    result = _check_classifier_backend(
        _stub_config(
            classifier_enabled=True,
            classifier_provider="typesafe-env",
            classifier_kwargs=("typesafe", {"model": "hy4", "base_url": "https://x", "timeout": 5}),
        )
    )

    assert result.status.value == "ok"
    assert (result.details or {}).get("model") == "hy4"


def test_env_contract_keys_lists_vendor_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vendor keys that synthesize the zero-config provider must be visible."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-value")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")

    result = _check_env_contract_keys(_stub_config())

    keys = (result.details or {}).get("keys", [])
    assert "OPENAI_API_KEY" in keys
    assert "OPENAI_BASE_URL" in keys
    assert "sk-secret-value" not in str(result.details)


def test_env_contract_keys_reports_none_when_unset() -> None:
    result = _check_env_contract_keys(_stub_config())

    assert result.status.value == "ok"
    assert "No environment-contract keys set" in result.message


def test_env_contract_keys_lists_role_and_provider_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOOTHE_MODEL", "openai:gpt-4o")
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__TYPE", "openai")

    keys = (_check_env_contract_keys(_stub_config()).details or {}).get("keys", [])

    assert "SOOTHE_MODEL" in keys
    assert "SOOTHE_PROVIDER_FOO__TYPE" in keys
