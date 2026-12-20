"""Environment contract for zero-config Soothe startup.

Soothe can run from environment variables alone: providers, role models,
embeddings, and the classifier backend are synthesized here when no YAML
config supplies them.

Precedence is **payload first** — every helper in this module is gap-fill only.
A block the config payload already defines (YAML init kwargs or a JSON
`SOOTHE_*` env blob) is never mutated, and contract keys that would have
filled it are reported as shadowed so the winning source stays visible in the
logs. Provider names declared through `SOOTHE_PROVIDER_<NAME>__*` are
normalized to lowercase so specs read the same way they are written.

Secrets stay in the environment; nothing here writes files or touches the
network.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from typing import Any

_logger = logging.getLogger(__name__)

ROLE_ENV_KEYS: dict[str, str] = {
    "default": "SOOTHE_MODEL",
    "fast": "SOOTHE_MODEL_FAST",
    "think": "SOOTHE_MODEL_THINK",
    "image": "SOOTHE_MODEL_IMAGE",
    "ocr": "SOOTHE_MODEL_OCR",
}
"""Router role → environment variable holding a `provider:model` spec."""

EMBEDDING_MODEL_ENV = "SOOTHE_EMBEDDING_MODEL"
"""Embedding model spec (`provider:model`)."""

EMBEDDING_DIMS_ENV = "SOOTHE_EMBEDDING_DIMENSIONS"
"""Embedding vector width. Deliberately not `SOOTHE_EMBEDDING_DIMS`: that name
maps to the removed top-level `embedding_dims` key and fails loudly."""

PROVIDER_ENV_PREFIX = "SOOTHE_PROVIDER_"
"""Prefix for `SOOTHE_PROVIDER_<NAME>__<FIELD>` provider declarations."""

CLASSIFIER_ENABLED_ENV = "SOOTHE_CLASSIFIER__ENABLED"
"""Explicit opt-in for the env-synthesized classifier backend."""

TYPESAFE_PROVIDER_NAME = "typesafe-env"
"""Provider name synthesized for the TypeSafe classifier backend."""

TYPESAFE_ENV_KEYS: dict[str, str] = {
    "TYPESAFE_API_KEY": "api_key",
    "TYPESAFE_BASE_URL": "api_base_url",
    "TYPESAFE_MODEL": "model",
    "TYPESAFE_TIMEOUT_SECONDS": "timeout_seconds",
    "TYPESAFE_MAX_STATES": "max_states_per_request",
}
"""TypeSafe classifier environment keys → `ModelProviderConfig` fields."""

IMPLICIT_PROVIDER_ENV = "SOOTHE_ALLOW_IMPLICIT_PROVIDER"
"""Opt-out for provider-reference validation (keeps the litellm fallback)."""

_PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def _get(obj: Any, key: str) -> Any:
    """Read *key* from a mapping or a model instance."""
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _env_value(env: Mapping[str, str], name: str) -> str | None:
    """Return a stripped environment value, or `None` when unset/blank."""
    raw = env.get(name)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def _parse_bool(name: str, raw: str) -> bool:
    """Parse a boolean environment value, failing loudly on anything else."""
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    msg = f"{name} must be a boolean (one of {sorted(_TRUE | _FALSE - {''})}), got {raw!r}."
    raise ValueError(msg)


def _parse_int(name: str, raw: str) -> int:
    """Parse an integer environment value."""
    try:
        return int(raw.strip())
    except ValueError as exc:
        msg = f"{name} must be an integer, got {raw!r}."
        raise ValueError(msg) from exc


def _parse_float(name: str, raw: str) -> float:
    """Parse a float environment value."""
    try:
        return float(raw.strip())
    except ValueError as exc:
        msg = f"{name} must be a number, got {raw!r}."
        raise ValueError(msg) from exc


def _parse_str_list(name: str, raw: str) -> list[str]:
    """Parse a comma-separated list environment value."""
    return [item.strip() for item in raw.split(",") if item.strip()]


_PROVIDER_FIELDS: dict[str, tuple[str, Any]] = {
    "TYPE": ("provider_type", str),
    "API_KEY": ("api_key", str),
    "BASE_URL": ("api_base_url", str),
    "MODELS": ("models", _parse_str_list),
    "STREAMING": ("streaming", _parse_bool),
    "MAX_TOKENS": ("max_tokens", _parse_int),
    "STREAM_TIMEOUT": ("stream_timeout", _parse_float),
    "MODEL": ("model", str),
    "TIMEOUT_SECONDS": ("timeout_seconds", _parse_int),
    "MAX_STATES_PER_REQUEST": ("max_states_per_request", _parse_int),
}
"""`SOOTHE_PROVIDER_<NAME>__<FIELD>` suffix → (`ModelProviderConfig` field, parser)."""


def provider_entries_from_env(env: Mapping[str, str]) -> list[dict[str, Any]]:
    """Build provider entries from `SOOTHE_PROVIDER_<NAME>__<FIELD>` variables.

    Provider names are normalized to lowercase, so `SOOTHE_PROVIDER_OPENAI__TYPE`
    declares the provider specs reference as `openai`.

    Args:
        env: Environment mapping to read.

    Returns:
        One dict per declared provider, in environment-name order.

    Raises:
        ValueError: If a variable has an unknown field suffix, an invalid
            provider name, or a value that fails its field parser.
    """
    by_name: dict[str, dict[str, Any]] = {}
    for key in sorted(env):
        if not key.startswith(PROVIDER_ENV_PREFIX):
            continue
        remainder = key[len(PROVIDER_ENV_PREFIX) :]
        if "__" not in remainder:
            continue
        raw_name, raw_field = remainder.split("__", 1)
        if not _PROVIDER_NAME_RE.match(raw_name):
            msg = (
                f"{key}: provider name {raw_name!r} must match "
                f"{_PROVIDER_NAME_RE.pattern} (letters, digits, '_', '-')."
            )
            raise ValueError(msg)
        name = raw_name.lower()
        field = raw_field.upper()
        if field not in _PROVIDER_FIELDS:
            allowed = ", ".join(sorted(_PROVIDER_FIELDS))
            msg = f"{key}: unknown provider field {raw_field!r}. Allowed fields: {allowed}."
            raise ValueError(msg)
        target, parser = _PROVIDER_FIELDS[field]
        raw_value = env[key]
        value = parser(key, raw_value) if parser is not str else raw_value.strip()
        entry = by_name.setdefault(name, {"name": name})
        entry[target] = value
    return [by_name[name] for name in sorted(by_name)]


def _implicit_providers_from_env(
    env: Mapping[str, str],
) -> tuple[list[dict[str, Any]], dict[str, str] | None, str | None]:
    """Build the legacy zero-config provider from vendor keys.

    Args:
        env: Environment mapping to read.

    Returns:
        Tuple of (provider entries, optional default router, log message).
    """
    openai_key = _env_value(env, "OPENAI_API_KEY")
    if openai_key:
        provider: dict[str, Any] = {
            "name": "openai",
            "provider_type": "openai",
            "api_key": openai_key,
        }
        openai_base = _env_value(env, "OPENAI_BASE_URL")
        if openai_base:
            provider["api_base_url"] = openai_base
        return [provider], None, "No providers in config; using OPENAI_API_KEY from environment."

    anthropic_key = _env_value(env, "ANTHROPIC_API_KEY")
    if anthropic_key:
        provider = {
            "name": "anthropic",
            "provider_type": "anthropic",
            "api_key": anthropic_key,
        }
        router = {"default": "anthropic:claude-sonnet-4-20250514"}
        return (
            [provider],
            router,
            "No providers in config; using ANTHROPIC_API_KEY from environment.",
        )

    return [], None, None


def _normalize_spec(spec: str) -> str:
    """Lowercase the provider part of each `provider:model` segment.

    Provider names declared through `SOOTHE_PROVIDER_<NAME>__*` are normalized
    to lowercase, so env-supplied specs must match that spelling.

    Args:
        spec: One or more `provider:model` segments joined by `;`.

    Returns:
        The spec with lowercased provider prefixes.
    """
    segments: list[str] = []
    for segment in str(spec).split(";"):
        stripped = segment.strip()
        if not stripped or ":" not in stripped:
            segments.append(segment)
            continue
        provider, _, model = stripped.partition(":")
        lead = segment[: len(segment) - len(segment.lstrip())]
        trail = segment[len(segment.rstrip()) :]
        segments.append(f"{lead}{provider.lower()}:{model}{trail}")
    return ";".join(segments)


def _role_router_from_env(env: Mapping[str, str]) -> dict[str, str] | None:
    """Build a router mapping from `SOOTHE_MODEL*` role variables.

    Args:
        env: Environment mapping to read.

    Returns:
        Role → spec mapping, or `None` when no role variable is set.

    Raises:
        ValueError: If a role variable is set without `SOOTHE_MODEL`, or a
            spec is not in `provider:model` form.
    """
    roles = {role: _env_value(env, key) for role, key in ROLE_ENV_KEYS.items()}
    set_roles = {role: spec for role, spec in roles.items() if spec}
    if not set_roles:
        return None
    if "default" not in set_roles:
        msg = (
            f"{ROLE_ENV_KEYS['default']} is required when any role variable is set "
            f"({', '.join(sorted(ROLE_ENV_KEYS.values()))})."
        )
        raise ValueError(msg)
    for role, spec in set_roles.items():
        for single in (part.strip() for part in spec.split(";")):
            if single and ":" not in single:
                msg = f"{ROLE_ENV_KEYS[role]} must use 'provider:model' form, got {spec!r}."
                raise ValueError(msg)
    return {role: _normalize_spec(spec) for role, spec in set_roles.items()}


def _embedding_profile_from_env(env: Mapping[str, str]) -> dict[str, Any] | None:
    """Build an embedding profile from the embedding contract variables.

    Args:
        env: Environment mapping to read.

    Returns:
        `embedding_profile` payload, or `None` when `SOOTHE_EMBEDDING_MODEL`
        is unset.

    Raises:
        ValueError: If the model spec is malformed or the width is missing.
    """
    model = _env_value(env, EMBEDDING_MODEL_ENV)
    if not model:
        return None
    if ":" not in model:
        msg = f"{EMBEDDING_MODEL_ENV} must use 'provider:model' form, got {model!r}."
        raise ValueError(msg)
    dims = _env_value(env, EMBEDDING_DIMS_ENV)
    if not dims:
        msg = (
            f"{EMBEDDING_DIMS_ENV} is required with {EMBEDDING_MODEL_ENV}: "
            "the vector width must match the model and is never guessed."
        )
        raise ValueError(msg)
    return {
        "model_role": _normalize_spec(model),
        "embedding_dims": _parse_int(EMBEDDING_DIMS_ENV, dims),
    }


def _typesafe_provider_from_env(env: Mapping[str, str]) -> dict[str, Any] | None:
    """Build the TypeSafe classifier provider entry from `TYPESAFE_*` variables.

    Args:
        env: Environment mapping to read.

    Returns:
        Provider entry, or `None` when `TYPESAFE_API_KEY` is unset.
    """
    if not _env_value(env, "TYPESAFE_API_KEY"):
        return None
    entry: dict[str, Any] = {"name": TYPESAFE_PROVIDER_NAME, "provider_type": "typesafe"}
    for key, field in TYPESAFE_ENV_KEYS.items():
        raw = _env_value(env, key)
        if raw is None:
            continue
        if field in {"timeout_seconds", "max_states_per_request"}:
            entry[field] = _parse_int(key, raw)
        else:
            entry[field] = raw
    return entry


def apply_env_contract(
    data: Any,
    env: Mapping[str, str] | None = None,
    *,
    contract_providers: list[dict[str, Any]] | None = None,
) -> Any:
    """Gap-fill a config payload from the environment contract.

    Never mutates a block the payload already defines (YAML init kwargs or a
    JSON `SOOTHE_*` env blob). Contract keys that would have filled such a
    block are logged as shadowed.

    Args:
        data: Raw config payload (init kwargs / YAML dict).
        env: Environment mapping; defaults to `os.environ`.
        contract_providers: Precomputed `SOOTHE_PROVIDER_*` entries; derived
            from `env` when omitted.

    Returns:
        The payload, possibly with synthesized blocks.

    Raises:
        ValueError: If a contract variable is malformed, incomplete, or
            inconsistent, or a reserved provider name is already taken by an
            incompatible entry.
    """
    if not isinstance(data, dict):
        return data
    environ: Mapping[str, str] = os.environ if env is None else env

    synthesized: list[str] = []
    shadowed: list[str] = []
    # Blocks the payload defines win; everything else is gap-fill territory.
    payload_blocks = {
        key
        for key in ("providers", "router_profiles", "embedding_profile", "classifier")
        if data.get(key)
    }

    role_router = _role_router_from_env(environ)

    if contract_providers is None:
        contract_providers = provider_entries_from_env(environ)
    if "providers" in payload_blocks:
        if contract_providers:
            shadowed.append(f"{PROVIDER_ENV_PREFIX}* ({len(contract_providers)} provider(s))")
    elif contract_providers:
        data["providers"] = contract_providers
        synthesized.append("providers=" + ",".join(p["name"] for p in contract_providers))
    else:
        implicit, implicit_router, message = _implicit_providers_from_env(environ)
        if implicit:
            data["providers"] = implicit
            if message:
                _logger.info(message)
            synthesized.append("providers=" + ",".join(p["name"] for p in implicit))
            # Role variables outrank the vendor-key default router.
            if implicit_router and role_router is None and "router_profiles" not in payload_blocks:
                data["router_profiles"] = [{"name": "default", "router": implicit_router}]

    if role_router:
        if "router_profiles" in payload_blocks:
            shadowed.extend(ROLE_ENV_KEYS[role] for role in sorted(role_router))
        else:
            data["router_profiles"] = [{"name": "default", "router": role_router}]
            synthesized.append("router_profiles=default(" + ",".join(sorted(role_router)) + ")")

    embedding_profile = _embedding_profile_from_env(environ)
    if embedding_profile:
        if "embedding_profile" in payload_blocks:
            shadowed.append(EMBEDDING_MODEL_ENV)
        else:
            data["embedding_profile"] = embedding_profile
            synthesized.append(
                f"embedding_profile={embedding_profile['model_role']}"
                f"/{embedding_profile['embedding_dims']}"
            )

    classifier_enabled_raw = environ.get(CLASSIFIER_ENABLED_ENV)
    typesafe_entry = _typesafe_provider_from_env(environ)
    if classifier_enabled_raw is not None and _parse_bool(
        CLASSIFIER_ENABLED_ENV, classifier_enabled_raw
    ):
        if "classifier" in payload_blocks:
            shadowed.append(CLASSIFIER_ENABLED_ENV)
        elif typesafe_entry is None:
            msg = (
                f"{CLASSIFIER_ENABLED_ENV} is set but TYPESAFE_API_KEY is missing; "
                "the classifier backend cannot be synthesized."
            )
            raise ValueError(msg)
        else:
            providers = list(data.get("providers") or [])
            existing = next(
                (p for p in providers if _get(p, "name") == TYPESAFE_PROVIDER_NAME), None
            )
            if existing is not None and _get(existing, "provider_type") != "typesafe":
                msg = (
                    f"Provider name {TYPESAFE_PROVIDER_NAME!r} is reserved for the TypeSafe "
                    "classifier backend; rename the configured provider or remove "
                    f"{CLASSIFIER_ENABLED_ENV}."
                )
                raise ValueError(msg)
            if existing is None and "providers" in payload_blocks:
                # The payload owns `providers`; never extend it from env.
                shadowed.extend([CLASSIFIER_ENABLED_ENV, *sorted(TYPESAFE_ENV_KEYS)])
            else:
                if existing is None:
                    providers.append(typesafe_entry)
                    data["providers"] = providers
                data["classifier"] = {"enabled": True, "provider": TYPESAFE_PROVIDER_NAME}
                synthesized.append(f"classifier={TYPESAFE_PROVIDER_NAME}")
    elif typesafe_entry is not None:
        _logger.info(
            "TYPESAFE_API_KEY is set but %s is not enabled; the classifier backend stays off.",
            CLASSIFIER_ENABLED_ENV,
        )

    if synthesized:
        _logger.info("Env contract synthesized: %s", "; ".join(synthesized))
    if shadowed:
        _logger.warning(
            "Env contract key(s) ignored because the config payload already defines the block "
            "(YAML or a JSON SOOTHE_* blob takes precedence): %s",
            ", ".join(shadowed),
        )
    return data


def _spec_offenders(label: str, value: str, provider_names: set[str]) -> list[str]:
    """Collect provider-reference problems for one spec value."""
    offenders: list[str] = []
    for single in (part.strip() for part in str(value).split(";")):
        if not single:
            continue
        if ":" not in single:
            offenders.append(f"{label}={single!r} is not in 'provider:model' form")
            continue
        provider = single.split(":", 1)[0]
        if provider not in provider_names:
            offenders.append(f"{label}={single!r} references undefined provider {provider!r}")
    return offenders


def implicit_provider_fallback_allowed(env: Mapping[str, str] | None = None) -> bool:
    """Whether `SOOTHE_ALLOW_IMPLICIT_PROVIDER` opts out of provider-ref checks.

    Args:
        env: Environment mapping; defaults to `os.environ`.

    Returns:
        True when the operator keeps the implicit litellm fallback.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    raw = environ.get(IMPLICIT_PROVIDER_ENV)
    if raw is None:
        return False
    return _parse_bool(IMPLICIT_PROVIDER_ENV, raw)


def validate_explicit_provider_refs(
    data: Any,
    *,
    explicit_providers: bool,
    env: Mapping[str, str] | None = None,
) -> Any:
    """Fail loudly when an explicitly configured role spec names an unknown provider.

    Validation applies only when the operator configured providers explicitly
    (a `providers` block in the payload, or `SOOTHE_PROVIDER_*` variables) —
    an implicitly bootstrapped provider set keeps today's litellm fallback.
    Only the active router profile's role specs are checked; the embedding
    profile is reported by `soothed doctor` instead, because a deployment may
    legitimately pair an explicit provider list with the default embedding spec
    and only use chat models.

    Args:
        data: Raw config payload (init kwargs / YAML dict).
        explicit_providers: Whether providers were configured explicitly rather
            than bootstrapped from vendor keys.
        env: Environment mapping; defaults to `os.environ`.

    Returns:
        The payload, unchanged.

    Raises:
        ValueError: If the active router profile references a provider that is
            not configured.
    """
    if not isinstance(data, dict) or not explicit_providers:
        return data
    environ: Mapping[str, str] = os.environ if env is None else env
    if implicit_provider_fallback_allowed(environ):
        return data

    provider_names = {
        name
        for name in (_get(p, "name") for p in (data.get("providers") or []))
        if isinstance(name, str)
    }
    if not provider_names:
        return data

    offenders: list[str] = []
    profiles = data.get("router_profiles")
    if isinstance(profiles, list) and profiles:
        env_profile = _env_value(environ, "SOOTHE_ACTIVE_ROUTER_PROFILE")
        effective = env_profile or str(data.get("active_router_profile") or "default")
        profile = next((p for p in profiles if _get(p, "name") == effective), None)
        router = _get(profile, "router") if profile is not None else None
        for role in ("default", "think", "fast", "image", "ocr"):
            spec = _get(router, role) if router is not None else None
            if spec:
                offenders.extend(
                    _spec_offenders(
                        f"router_profiles[{effective}].router.{role}", spec, provider_names
                    )
                )

    if offenders:
        msg = (
            "Model spec(s) reference providers that are not configured: "
            + "; ".join(offenders)
            + f". Configured providers: {sorted(provider_names)}. Add the provider, fix the spec, "
            f"or set {IMPLICIT_PROVIDER_ENV}=1 to keep the implicit litellm fallback."
        )
        raise ValueError(msg)
    return data
