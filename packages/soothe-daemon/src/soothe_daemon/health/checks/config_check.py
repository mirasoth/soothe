"""Configuration health check implementation."""

import os
from pathlib import Path

from soothe.config import SOOTHE_HOME, SootheConfig
from soothe.config.env_contract import (
    CLASSIFIER_ENABLED_ENV,
    EMBEDDING_DIMS_ENV,
    EMBEDDING_MODEL_ENV,
    IMPLICIT_PROVIDER_ENV,
    PROVIDER_ENV_PREFIX,
    ROLE_ENV_KEYS,
    TYPESAFE_ENV_KEYS,
    implicit_provider_fallback_allowed,
)

from soothe_daemon.health.formatters import aggregate_status
from soothe_daemon.health.models import CategoryResult, CheckResult, CheckStatus


def _check_config_file(config: SootheConfig | None) -> CheckResult:
    """Check if config file exists and is valid."""
    if config is None:
        return CheckResult(
            name="config_file_valid",
            status=CheckStatus.WARNING,
            message="No configuration loaded (optional for basic usage)",
            details={
                "impact": "Cannot run config-driven checks",
                "remediation": "Create ~/.soothe and add config/nano.yml (see docs/user_guide.md)",
            },
        )

    # Config is already loaded and validated by Pydantic
    return CheckResult(
        name="config_file_valid",
        status=CheckStatus.OK,
        message="Configuration file is valid",
    )


def _check_env_vars_resolved(config: SootheConfig | None) -> CheckResult:
    """Check if environment variables are resolved for active-profile providers."""
    if config is None:
        return CheckResult(
            name="env_vars_resolved",
            status=CheckStatus.SKIPPED,
            message="Skipped (no config loaded)",
        )

    from soothe_nano.diagnose.providers import active_provider_names

    active = active_provider_names(config)
    unresolved = [
        f"{provider.name}.api_key"
        for provider in config.providers
        if provider.api_key and "${" in provider.api_key and (not active or provider.name in active)
    ]

    if unresolved:
        return CheckResult(
            name="env_vars_resolved",
            status=CheckStatus.WARNING,
            message=f"Unresolved environment variables in: {', '.join(unresolved)}",
            details={
                "fields": unresolved,
                "remediation": "Set the required environment variables or update config",
            },
        )

    return CheckResult(
        name="env_vars_resolved",
        status=CheckStatus.OK,
        message="All environment variables resolved for active providers",
    )


def _check_default_model(config: SootheConfig | None) -> CheckResult:
    """Check if default model is configured."""
    if config is None:
        return CheckResult(
            name="default_model_configured",
            status=CheckStatus.SKIPPED,
            message="Skipped (no config loaded)",
        )

    try:
        # Try to resolve the default model
        default_model = config.router.default
        provider_name, model_name = (
            default_model.split(":", 1) if ":" in default_model else (default_model, "default")
        )

        # Verify provider exists
        provider_names = [p.name for p in config.providers]
        if provider_name not in provider_names:
            if implicit_provider_fallback_allowed():
                return CheckResult(
                    name="default_model_configured",
                    status=CheckStatus.WARNING,
                    message=(
                        f"Default model provider '{provider_name}' is not configured; "
                        f"{IMPLICIT_PROVIDER_ENV} keeps the implicit litellm fallback"
                    ),
                    details={
                        "default": default_model,
                        "available_providers": provider_names,
                    },
                )
            return CheckResult(
                name="default_model_configured",
                status=CheckStatus.ERROR,
                message=f"Default model provider '{provider_name}' not configured",
                details={
                    "default": default_model,
                    "available_providers": provider_names,
                    "remediation": f"Add provider '{provider_name}' to config or change router.default",
                },
            )

        return CheckResult(
            name="default_model_configured",
            status=CheckStatus.OK,
            message=f"Default model: {provider_name}/{model_name}",
            details={"provider": provider_name, "model": model_name},
        )

    except Exception as e:
        return CheckResult(
            name="default_model_configured",
            status=CheckStatus.ERROR,
            message=f"Failed to resolve default model: {e}",
        )


def _check_soothe_home() -> CheckResult:
    """Check SOOTHE_HOME directory exists and has correct permissions."""
    home = Path(SOOTHE_HOME).expanduser()

    if not home.exists():
        return CheckResult(
            name="soothe_home_exists",
            status=CheckStatus.ERROR,
            message=f"SOOTHE_HOME directory not found: {home}",
            details={
                "path": str(home),
                "remediation": "Create ~/.soothe directory with expected layout (see docs/user_guide.md)",
            },
        )

    # Check if we can write to it
    if not home.is_dir():
        return CheckResult(
            name="soothe_home_exists",
            status=CheckStatus.ERROR,
            message=f"SOOTHE_HOME is not a directory: {home}",
            details={"path": str(home)},
        )

    # Check write permissions
    test_file = home / ".health_check_test"
    try:
        test_file.touch()
        test_file.unlink()
    except PermissionError:
        return CheckResult(
            name="soothe_home_exists",
            status=CheckStatus.ERROR,
            message=f"SOOTHE_HOME not writable: {home}",
            details={"path": str(home), "remediation": "Fix directory permissions"},
        )

    # Required top-level dirs for a modern install (see Installation.md / soothed setup).
    # ``memory`` is created lazily by MemU when enabled; ``Workspace`` was a legacy
    # default — workspaces live under ``data/workspaces/`` (RFC-621).
    required_subdirs = ["config", "data", "logs"]
    missing = [subdir for subdir in required_subdirs if not (home / subdir).exists()]

    if missing:
        return CheckResult(
            name="soothe_home_exists",
            status=CheckStatus.WARNING,
            message=f"SOOTHE_HOME exists but missing subdirectories: {', '.join(missing)}",
            details={
                "path": str(home),
                "missing": missing,
                "remediation": "Run `soothed setup` or create the missing dirs under SOOTHE_HOME",
            },
        )

    return CheckResult(
        name="soothe_home_exists",
        status=CheckStatus.OK,
        message=f"SOOTHE_HOME directory ready: {home}",
        details={"path": str(home)},
    )


def _spec_provider(spec: str) -> str:
    """Return the provider part of a `provider:model` spec."""
    return spec.split(":", 1)[0] if ":" in spec else spec


def _check_provider_references(config: SootheConfig | None) -> CheckResult:
    """Report model specs that reference providers which are not configured."""
    if config is None:
        return CheckResult(
            name="provider_references",
            status=CheckStatus.SKIPPED,
            message="Skipped (no config loaded)",
        )

    provider_names = {p.name for p in config.providers}
    if not provider_names:
        return CheckResult(
            name="provider_references",
            status=CheckStatus.WARNING,
            message="No providers configured; model specs fall back to litellm environment defaults",
            details={
                "remediation": (
                    "Set OPENAI_API_KEY / ANTHROPIC_API_KEY, declare SOOTHE_PROVIDER_<NAME>__*, "
                    "or add a providers block to the YAML config"
                )
            },
        )

    role_offenders: list[str] = []
    for role in ("default", "think", "fast", "image", "ocr"):
        spec = getattr(config.router, role, None)
        if not spec:
            continue
        for single in (part.strip() for part in str(spec).split(";")):
            if single and _spec_provider(single) not in provider_names:
                role_offenders.append(f"router.{role}={single}")

    embedding_spec = config.embedding_model
    embedding_unresolved = _spec_provider(embedding_spec) not in provider_names

    if role_offenders:
        if implicit_provider_fallback_allowed():
            return CheckResult(
                name="provider_references",
                status=CheckStatus.WARNING,
                message=(
                    "Model spec(s) reference unconfigured providers "
                    f"(implicit fallback kept by {IMPLICIT_PROVIDER_ENV}): "
                    f"{', '.join(role_offenders)}"
                ),
                details={
                    "specs": role_offenders,
                    "available_providers": sorted(provider_names),
                    "remediation": (
                        "Add the provider or fix the spec to drop the implicit litellm fallback"
                    ),
                },
            )
        return CheckResult(
            name="provider_references",
            status=CheckStatus.ERROR,
            message=f"Model spec(s) reference unconfigured providers: {', '.join(role_offenders)}",
            details={
                "specs": role_offenders,
                "available_providers": sorted(provider_names),
                "remediation": (
                    "Add the provider, fix the spec, or set "
                    f"{IMPLICIT_PROVIDER_ENV}=1 to keep the implicit litellm fallback"
                ),
            },
        )

    if embedding_unresolved:
        return CheckResult(
            name="provider_references",
            status=CheckStatus.WARNING,
            message=f"Embedding spec {embedding_spec} references an unconfigured provider",
            details={
                "embedding_model": embedding_spec,
                "available_providers": sorted(provider_names),
                "remediation": (
                    "Set SOOTHE_EMBEDDING_MODEL / SOOTHE_EMBEDDING_DIMENSIONS, or add the "
                    "provider to the YAML config; embedding calls will fail until then"
                ),
            },
        )

    return CheckResult(
        name="provider_references",
        status=CheckStatus.OK,
        message="All model specs reference configured providers",
        details={"providers": sorted(provider_names)},
    )


def _check_classifier_backend(config: SootheConfig | None) -> CheckResult:
    """Report whether the classifier backend is enabled and resolvable."""
    if config is None:
        return CheckResult(
            name="classifier_backend",
            status=CheckStatus.SKIPPED,
            message="Skipped (no config loaded)",
        )

    if not config.classifier.enabled:
        return CheckResult(
            name="classifier_backend",
            status=CheckStatus.OK,
            message="Classifier disabled",
        )

    resolved = config.classifier_provider_kwargs()
    if resolved is None:
        return CheckResult(
            name="classifier_backend",
            status=CheckStatus.WARNING,
            message=f"Classifier enabled but provider '{config.classifier.provider}' is not configured",
            details={
                "remediation": (
                    "Add a provider_type: typesafe entry and point classifier.provider at it, or set "
                    f"TYPESAFE_API_KEY with {CLASSIFIER_ENABLED_ENV}=true"
                )
            },
        )

    _provider_type, kwargs = resolved
    return CheckResult(
        name="classifier_backend",
        status=CheckStatus.OK,
        message=f"Classifier backend ready: {config.classifier.provider}",
        details={
            "model": kwargs.get("model"),
            "base_url": kwargs.get("base_url"),
            "timeout": kwargs.get("timeout"),
        },
    )


def _check_env_contract_keys(config: SootheConfig | None) -> CheckResult:
    """List environment-contract keys in effect for this process."""
    if config is None:
        return CheckResult(
            name="env_contract_keys",
            status=CheckStatus.SKIPPED,
            message="Skipped (no config loaded)",
        )

    known = set(ROLE_ENV_KEYS.values()) | {
        EMBEDDING_MODEL_ENV,
        EMBEDDING_DIMS_ENV,
        CLASSIFIER_ENABLED_ENV,
        IMPLICIT_PROVIDER_ENV,
        "SOOTHE_ACTIVE_ROUTER_PROFILE",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        *TYPESAFE_ENV_KEYS,
    }
    keys = sorted(key for key in os.environ if key in known or key.startswith(PROVIDER_ENV_PREFIX))
    if not keys:
        return CheckResult(
            name="env_contract_keys",
            status=CheckStatus.OK,
            message="No environment-contract keys set",
        )
    return CheckResult(
        name="env_contract_keys",
        status=CheckStatus.OK,
        message=f"{len(keys)} environment-contract key(s) set (config payload takes precedence)",
        details={
            "keys": keys,
            "note": (
                "A key is ignored when the config payload (YAML or a JSON SOOTHE_* blob) "
                "already defines the matching block"
            ),
        },
    )


async def check_config(config: SootheConfig | None = None) -> CategoryResult:
    """Check configuration format and values.

    Args:
        config: SootheConfig instance to check

    Returns:
        CategoryResult with config check results
    """
    checks = [
        _check_config_file(config),
        _check_env_vars_resolved(config),
        _check_default_model(config),
        _check_provider_references(config),
        _check_classifier_backend(config),
        _check_env_contract_keys(config),
        _check_soothe_home(),
    ]

    overall_status = aggregate_status([check.status for check in checks])

    return CategoryResult(
        category="configuration",
        status=overall_status,
        checks=checks,
    )
