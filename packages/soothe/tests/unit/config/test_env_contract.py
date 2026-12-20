"""Tests for the environment contract (zero-config startup, YAML-first)."""

from __future__ import annotations

import logging
import os

import pytest
from pydantic import ValidationError

from soothe.config import SootheConfig
from soothe.config.env_contract import TYPESAFE_PROVIDER_NAME, apply_env_contract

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


def test_env_only_synthesizes_every_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """Providers, roles, embedding, and classifier all come from env alone."""
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("SOOTHE_MODEL", "openai:hy4-flash")
    monkeypatch.setenv("SOOTHE_MODEL_FAST", "openai:hy4-flash;openai:hy4")
    monkeypatch.setenv("SOOTHE_EMBEDDING_MODEL", "openai:emb-1")
    monkeypatch.setenv("SOOTHE_EMBEDDING_DIMENSIONS", "1024")
    monkeypatch.setenv("SOOTHE_CLASSIFIER__ENABLED", "true")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key")
    monkeypatch.setenv("TYPESAFE_BASE_URL", "https://typesafe.invalid")
    monkeypatch.setenv("TYPESAFE_MODEL", "nanojev")

    cfg = SootheConfig()

    assert [(p.name, p.provider_type) for p in cfg.providers] == [
        ("openai", "openai"),
        (TYPESAFE_PROVIDER_NAME, "typesafe"),
    ]
    assert cfg.router.default == "openai:hy4-flash"
    assert cfg.router.fast == "openai:hy4-flash;openai:hy4"
    assert cfg.embedding_model == "openai:emb-1"
    assert cfg.embedding_dims == 1024
    assert cfg.classifier.enabled is True
    assert cfg.classifier.provider == TYPESAFE_PROVIDER_NAME

    resolved = cfg.classifier_provider_kwargs()
    assert resolved is not None
    _provider_type, kwargs = resolved
    assert kwargs["api_key"] == "ts-key"
    assert kwargs["base_url"] == "https://typesafe.invalid"
    assert kwargs["model"] == "nanojev"


def test_role_variable_without_default_role_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A role variable without `SOOTHE_MODEL` is an error, never a guess."""
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("SOOTHE_MODEL_FAST", "openai:hy4-flash")

    with pytest.raises(ValidationError, match="SOOTHE_MODEL is required"):
        SootheConfig()


def test_role_spec_must_use_provider_model_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """Role specs without a provider prefix are rejected."""
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("SOOTHE_MODEL", "hy4-flash")

    with pytest.raises(ValidationError, match="must use 'provider:model' form"):
        SootheConfig()


def test_embedding_model_requires_dimensions(monkeypatch: pytest.MonkeyPatch) -> None:
    """The vector width is never guessed from the model name."""
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("SOOTHE_EMBEDDING_MODEL", "openai:emb-1")

    with pytest.raises(ValidationError, match="SOOTHE_EMBEDDING_DIMENSIONS is required"):
        SootheConfig()


def test_embedding_dimensions_must_be_integer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-numeric width fails loudly."""
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("SOOTHE_EMBEDDING_MODEL", "openai:emb-1")
    monkeypatch.setenv("SOOTHE_EMBEDDING_DIMENSIONS", "wide")

    with pytest.raises(ValidationError, match="SOOTHE_EMBEDDING_DIMENSIONS must be an integer"):
        SootheConfig()


def test_provider_contract_synthesizes_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    """`SOOTHE_PROVIDER_<NAME>__<FIELD>` builds typed provider entries."""
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__API_KEY", "foo-key")
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__BASE_URL", "https://foo.invalid/v1")
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__TYPE", "openai")
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__MODELS", "a, b")
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__STREAMING", "false")
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__MAX_TOKENS", "4096")
    monkeypatch.setenv("SOOTHE_MODEL", "FOO:a")

    cfg = SootheConfig()

    (provider,) = cfg.providers
    assert provider.name == "foo"
    assert provider.api_key == "foo-key"
    assert provider.api_base_url == "https://foo.invalid/v1"
    assert provider.models == ["a", "b"]
    assert provider.streaming is False
    assert provider.max_tokens == 4096
    assert cfg.router.default == "foo:a"


def test_env_provider_declarations_enable_explicit_reference_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Env-declared providers synthesize entries and turn on ref validation."""
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__TYPE", "openai")
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__API_KEY", "foo-key")
    monkeypatch.setenv("SOOTHE_MODEL", "bar:model")

    with pytest.raises(ValidationError, match="references undefined provider 'bar'"):
        SootheConfig()


def test_apply_env_contract_honors_explicit_env_mapping() -> None:
    """The public helper reads only the supplied environment mapping."""
    payload = apply_env_contract(
        {}, env={"SOOTHE_PROVIDER_FOO__TYPE": "openai", "SOOTHE_MODEL": "FOO:model"}
    )

    assert payload["providers"] == [{"name": "foo", "provider_type": "openai"}]
    assert payload["router_profiles"] == [{"name": "default", "router": {"default": "foo:model"}}]


def test_provider_contract_rejects_unknown_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """A misspelled field suffix fails instead of being ignored."""
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__API_KEY", "foo-key")
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__BOGUS", "x")

    with pytest.raises(ValidationError, match="unknown provider field 'BOGUS'"):
        SootheConfig()


def test_provider_contract_rejects_invalid_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provider names must be usable inside `provider:model` specs."""
    monkeypatch.setenv("SOOTHE_PROVIDER__X__API_KEY", "foo-key")

    with pytest.raises(ValidationError, match="provider name '_X' must match"):
        SootheConfig()


def test_yaml_router_profiles_shadow_role_env(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """YAML router profiles win; the shadowed env key is reported."""
    monkeypatch.setenv("SOOTHE_MODEL", "openai:env-model")
    caplog.set_level(logging.WARNING, logger="soothe.config.env_contract")

    cfg = SootheConfig(
        providers=[{"name": "yamlprov", "provider_type": "openai", "api_key": "y"}],
        router_profiles=[{"name": "default", "router": {"default": "yamlprov:yaml-model"}}],
    )

    assert cfg.router.default == "yamlprov:yaml-model"
    assert "SOOTHE_MODEL" in caplog.text
    assert "already defines the block" in caplog.text


def test_yaml_providers_shadow_provider_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """A YAML `providers` block is never extended by `SOOTHE_PROVIDER_*`."""
    monkeypatch.setenv("SOOTHE_PROVIDER_FOO__API_KEY", "foo-key")

    cfg = SootheConfig(providers=[{"name": "yamlprov", "provider_type": "openai", "api_key": "y"}])

    assert [p.name for p in cfg.providers] == ["yamlprov"]


def test_yaml_embedding_profile_shadows_embedding_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit embedding profile wins over the env contract."""
    monkeypatch.setenv("SOOTHE_EMBEDDING_MODEL", "openai:env-emb")
    monkeypatch.setenv("SOOTHE_EMBEDDING_DIMENSIONS", "1024")

    cfg = SootheConfig(embedding_profile={"model_role": "openai:yaml-emb", "embedding_dims": 768})

    assert cfg.embedding_model == "openai:yaml-emb"
    assert cfg.embedding_dims == 768


def test_yaml_classifier_shadows_classifier_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A YAML classifier block wins; the env backend is not synthesized."""
    monkeypatch.setenv("SOOTHE_CLASSIFIER__ENABLED", "true")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key")

    cfg = SootheConfig(
        providers=[{"name": "yaml-ts", "provider_type": "typesafe", "api_key": "y"}],
        classifier={"enabled": False, "provider": "yaml-ts"},
    )

    assert cfg.classifier.enabled is False
    assert [p.name for p in cfg.providers] == ["yaml-ts"]


def test_typesafe_key_alone_does_not_enable_classifier(monkeypatch: pytest.MonkeyPatch) -> None:
    """A present key never silently switches the decision path on."""
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key")

    cfg = SootheConfig()

    assert cfg.classifier.enabled is False
    assert [p.name for p in cfg.providers] == ["openai"]


def test_classifier_enabled_without_key_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit enablement without credentials is an error."""
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("SOOTHE_CLASSIFIER__ENABLED", "true")

    with pytest.raises(ValidationError, match="TYPESAFE_API_KEY is missing"):
        SootheConfig()


def test_classifier_enabled_rejects_non_boolean(monkeypatch: pytest.MonkeyPatch) -> None:
    """Garbage in the enable switch fails loudly."""
    monkeypatch.setenv("SOOTHE_CLASSIFIER__ENABLED", "maybe")

    with pytest.raises(ValidationError, match="SOOTHE_CLASSIFIER__ENABLED must be a boolean"):
        SootheConfig()


def test_explicit_provider_reference_fails_loudly() -> None:
    """A role spec naming an unconfigured provider aborts config load."""
    with pytest.raises(ValidationError, match="references undefined provider 'b'"):
        SootheConfig(
            providers=[{"name": "a", "provider_type": "openai", "api_key": "k"}],
            router_profiles=[{"name": "default", "router": {"default": "b:m"}}],
        )


def test_implicit_provider_opt_out_allows_unknown_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`SOOTHE_ALLOW_IMPLICIT_PROVIDER` keeps the litellm fallback."""
    monkeypatch.setenv("SOOTHE_ALLOW_IMPLICIT_PROVIDER", "1")

    cfg = SootheConfig(
        providers=[{"name": "a", "provider_type": "openai", "api_key": "k"}],
        router_profiles=[{"name": "default", "router": {"default": "b:m"}}],
    )

    assert cfg.router.default == "b:m"


def test_implicit_bootstrap_skips_reference_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vendor-key bootstrap must not turn existing YAML specs into errors."""
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")

    cfg = SootheConfig(router_profiles=[{"name": "default", "router": {"default": "omlx:test"}}])

    assert [p.name for p in cfg.providers] == ["openai"]
    assert cfg.router.default == "omlx:test"


def test_openai_implicit_bootstrap_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """The legacy zero-config provider path keeps its behaviour."""
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")

    cfg = SootheConfig()

    (provider,) = cfg.providers
    assert provider.name == "openai"
    assert provider.provider_type == "openai"
    assert provider.api_key == "dummy-key"
    assert provider.api_base_url == "https://example.invalid/v1"


def test_anthropic_implicit_bootstrap_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Anthropic bootstrap still synthesizes its default router profile."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-key")

    cfg = SootheConfig()

    assert [p.name for p in cfg.providers] == ["anthropic"]
    assert cfg.router.default == "anthropic:claude-sonnet-4-20250514"


def test_role_env_outranks_vendor_key_default_router(monkeypatch: pytest.MonkeyPatch) -> None:
    """`SOOTHE_MODEL*` wins over the implicit vendor-key router."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("SOOTHE_MODEL", "anthropic:claude-opus-4")

    cfg = SootheConfig()

    assert cfg.router.default == "anthropic:claude-opus-4"


def test_classifier_env_never_extends_payload_providers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A payload `providers` block is not extended by the classifier env keys."""
    monkeypatch.setenv("SOOTHE_CLASSIFIER__ENABLED", "true")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key")
    caplog.set_level(logging.WARNING, logger="soothe.config.env_contract")

    cfg = SootheConfig(providers=[{"name": "yamlprov", "provider_type": "openai", "api_key": "y"}])

    assert [p.name for p in cfg.providers] == ["yamlprov"]
    assert cfg.classifier.enabled is False
    assert "SOOTHE_CLASSIFIER__ENABLED" in caplog.text


def test_classifier_env_rejects_reserved_name_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-TypeSafe provider may not squat on the reserved classifier name."""
    monkeypatch.setenv("SOOTHE_CLASSIFIER__ENABLED", "true")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key")

    with pytest.raises(ValidationError, match="reserved for the TypeSafe"):
        SootheConfig(
            providers=[
                {
                    "name": TYPESAFE_PROVIDER_NAME,
                    "provider_type": "openai",
                    "api_key": "y",
                }
            ]
        )


def test_classifier_env_reuses_existing_typesafe_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already-configured TypeSafe entry is reused, not duplicated."""
    monkeypatch.setenv("SOOTHE_CLASSIFIER__ENABLED", "true")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key")

    cfg = SootheConfig(
        providers=[
            {
                "name": TYPESAFE_PROVIDER_NAME,
                "provider_type": "typesafe",
                "api_key": "yaml-key",
            }
        ]
    )

    assert [p.name for p in cfg.providers] == [TYPESAFE_PROVIDER_NAME]
    assert cfg.providers[0].api_key == "yaml-key"
    assert cfg.classifier.enabled is True
    assert cfg.classifier.provider == TYPESAFE_PROVIDER_NAME
