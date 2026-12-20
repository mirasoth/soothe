# IG-844: Env-First Zero-Config — Soothe Runs From Environment Alone

**Created**: 2026-12-17
**Status**: Implemented (Slice 1); Slices 2–3 partial
**Scope**: `packages/soothe/src/soothe/config/`,
`packages/soothe-daemon/src/soothe_daemon/health/checks/`
**Origin**: Operator request after a live verification on 2026-12-17: with
`~/.soothe/config/nano.yml` and `~/.soothe/config/soothe.yml` removed, the daemon
booted from `OPENAI_API_KEY` + `OPENAI_BASE_URL` alone and reported
`readiness state: ready`, but the first real model call failed —
`litellm.APIError: The model 'gpt-4o-mini' is not authorized for this API key`.
The endpoint (`https://tokenlink.woa.com/openapi/v1`) serves only
`hy3` / `hy4` / `hy4-flash`. Env-only booting works; env-only *executing* does
not, because model selection, embedding selection, and the classifier backend
have no environment surface. Assumption for this draft: `TYPESAFE_API_KEY` can
also be provided.

## Requirement

Soothe must be executable with **environment variables only** — no `nano.yml`,
no `soothe.yml`, no `daemon.yml` — for the full turn path (chat models per role,
embeddings, classifier decisions), while YAML stays authoritative for every key
it defines and remains a supported, optional overlay.

**Operator decision (2026-12-17): precedence stays YAML > env.** When a YAML
config exists, YAML wins; environment variables only fill what YAML does not
define. This draft therefore adds an env *surface*, never an env *override*
layer.

## Problem

### What already works (verified 2026-12-17)

- Daemon falls back to defaults when the agent config file is missing
  (`packages/soothe-daemon/src/soothe_daemon/config/settings.py:232-249`).
- `SootheDaemonConfig` is fully env-addressable
  (`model_config` with `env_prefix="SOOTHE_DAEMON_"` + `env_nested_delimiter="__"`,
  `soothe-daemon/src/soothe_daemon/config/settings.py:48`).
- Provider bootstrap from `OPENAI_API_KEY` / `OPENAI_BASE_URL` /
  `ANTHROPIC_API_KEY` (`packages/soothe/src/soothe/config/settings.py:267-310`).
- Derived fields fail loudly when addressed from env: `SOOTHE_EMBEDDING_DIMS`
  raises `ValueError, Top-level embedding_dims removed…` (probe).
- Isolated boot with only the two OpenAI vars: WS listener up, CoreAgent ready,
  sqlite stores + cron started, `soothed doctor` →
  `configuration ok`, `persistence ok`, `daemon ok (readiness=ready)`.

### The gaps

1. **Model selection is hardcoded.** Router/embedding defaults come from nano
   (`soothe/config/settings.py:62-72` → `soothe_nano/config/models.py:221`
   `default="openai:gpt-4o-mini"`, `:275-276`
   `model_role="openai:text-embedding-3-small"`, `embedding_dims=1536`).
   There is no env var for any role. `SOOTHE_ROUTER_DEFAULT` does not exist;
   only the whole-profile JSON blob `SOOTHE_ROUTER_PROFILES` works.
2. **No nested env addressing on the agent config.**
   `SootheConfig.model_config = {"env_prefix": "SOOTHE_", "extra": "ignore"}`
   (`settings.py:169`) has no `env_nested_delimiter`. Probe: with the current
   model, `SOOTHE_AGENT__LOOP__MAX_ITERATIONS=7` and
   `SOOTHE_OBSERVABILITY__LOG_FILE_LEVEL=DEBUG` are ignored
   (`max_iterations=99`, `INFO`); a subclass adding
   `env_nested_delimiter="__"` applies both (`7`, `DEBUG`).
3. **Precedence is YAML > env — now the decided contract, not a defect.**
   `from_yaml_file` / `from_split_yaml_files` build via `cls(**data)`
   (`settings.py:187-215`) and pydantic-settings ranks init kwargs above env.
   Probe: with a YAML providing `providers` / `router_profiles` /
   `embedding_profile`, the env `SOOTHE_ROUTER_PROFILES`,
   `SOOTHE_EMBEDDING_PROFILE` and the `OPENAI_*` bootstrap were all ignored. Env
   is a gap-filler, so every new contract key must be gap-fill only and must
   report which source won.
4. **The classifier cannot be configured from env.** Resolution requires
   `classifier.enabled` plus a `providers` entry with
   `provider_type: typesafe` bound by name
   (`settings.py:644`, `:881-945`); `build_classifier`
   (`soothe/sloop/clarification/typesafe_client.py:152-239`) only constructs
   after that resolution succeeds, and only then does the client fall back to
   `TYPESAFE_API_KEY` when `api_key` is absent. Probe: with no config,
   `classifier_provider_kwargs()` returns `None` and every call logs
   `Classifier provider 'local-nanojev' not found among providers`.
5. **Unknown providers degrade silently.** `ProviderRegistry.resolve`
   (`soothe_nano/llm/registry.py:176-215`) falls back to
   `litellm_model=openai/<model>`, `api_base=None`, `api_key=None` for an
   undefined provider name (probe: `ghost:some-model`). A typo silently targets
   `api.openai.com`.
6. **Informal env conventions exist but are undocumented as contract.**
   `SOOTHE_SETUP_MODEL` is read only by the setup wizard
   (`soothe-daemon/src/soothe_daemon/setup/provider.py:223`).
7. **Docs are wrong in a way that blocks env-only users.**
   `docs/wiki/configuration-guide/environment-variables.md:48,86,108,115,220,261`
   show `SOOTHE_EMBEDDING_PROFILE` as a JSON **array**; the field is a single
   `EmbeddingProfile`, so the array form raises
   `ValidationError: Input should be a valid dictionary or instance of
   EmbeddingProfile` (probe). The object form works.
8. **Implicit dotenv sources blur "env-only".** `bootstrap_dotenv`
   (`soothe-daemon/src/soothe_daemon/bootstrap/env.py`) loads the nearest `.env`
   walking up from the invocation dir plus `$SOOTHE_HOME/.env`
   (`override=False`). Probe: `TYPESAFE_API_KEY` appeared in a clean
   `env -i` run purely from `~/.soothe/.env`.

## Design Decisions

| Decision | Choice |
|---|---|
| Layering | **YAML first; env only gap-fills.** No env key overrides a value YAML defines. Two env tiers, both gap-fill only: **Tier A — explicit `SOOTHE_*`** (the new contract: roles, embedding, providers, classifier) and **Tier B — implicit vendor keys** (`OPENAI_*`, `ANTHROPIC_*`, `TYPESAFE_*`, today's bootstrap). Granularity is **per top-level block / leaf key**, not whole file. |
| YAML | Never removed. Optional overlay; `--soothe-config` / `SOOTHE_DAEMON_SOOTHE_CONFIG_PATH` unchanged. |
| Role models | `SOOTHE_MODEL` (default role), `SOOTHE_MODEL_FAST`, `SOOTHE_MODEL_THINK`, `SOOTHE_MODEL_IMAGE`, `SOOTHE_MODEL_OCR`. Value must be `provider:model`; `;`-separated multi-spec pools keep working via `parse_model_specs` (`settings.py:978-992`). |
| Embedding | `SOOTHE_EMBEDDING_MODEL` (`provider:model`) + `SOOTHE_EMBEDDING_DIMENSIONS` (see deviation 1 — `SOOTHE_EMBEDDING_DIMS` is rejected). |
| Multi-provider | `SOOTHE_PROVIDER_<NAME>__{TYPE,API_KEY,BASE_URL,MODELS,STREAMING,MAX_TOKENS,STREAM_TIMEOUT}`, synthesized by scanning the env prefix; `<NAME>` normalized to the provider name used in specs. |
| Classifier | `TYPESAFE_API_KEY` + optional `TYPESAFE_BASE_URL` / `TYPESAFE_MODEL` / `TYPESAFE_TIMEOUT_SECONDS` / `TYPESAFE_MAX_STATES` synthesize a `provider_type: typesafe` entry and bind `classifier.provider` to it. Enablement stays **explicit** (`SOOTHE_CLASSIFIER__ENABLED=true`) — a present key must not silently switch decision paths. |
| Nested scalars | Enable `env_nested_delimiter="__"` on `SootheConfig` (probe-verified) so `SOOTHE_PERSISTENCE__DEFAULT_BACKEND`, `SOOTHE_OBSERVABILITY__LOG_FILE_LEVEL`, `SOOTHE_AGENT__LOOP__MAX_ITERATIONS`, `SOOTHE_CLASSIFIER__*` work like the daemon's `SOOTHE_DAEMON_*__*`. Gap-fill per leaf key; YAML keeps precedence. |
| Complex structures | Keep the JSON-blob escape hatches (`SOOTHE_PROVIDERS`, `SOOTHE_ROUTER_PROFILES`, `SOOTHE_EMBEDDING_PROFILE`, `SOOTHE_PERSISTENCE`, `SOOTHE_VECTOR_STORES`, `SOOTHE_VECTOR_STORE_ROUTER`, `SOOTHE_WORKSPACE_MOUNT`). |
| Unknown provider in a spec | **Fail loud at config load** (new validation), with an explicit opt-out `SOOTHE_ALLOW_IMPLICIT_PROVIDER=1` if the current litellm-default behaviour is ever wanted deliberately. |
| Malformed spec | `SOOTHE_MODEL` without a `provider:` prefix is an error. No prefix guessing, no keyword heuristics. |
| Secrets | Env stays the secret carrier; `$SOOTHE_HOME/.env` remains supported but must be documented as an implicit source, never required. |
| Observability | One startup log line per resolved key with provenance (`env` / `yaml` / `default`) and masked secrets; `soothed doctor` gains an `env_contract` category. |

### Precedence (decided: YAML > env)

```
CLI args  >  YAML (with ${VAR} expanded)  >  env (Tier A + Tier B, gap-fill only)  >  model defaults
```

This is what pydantic-settings already does — init kwargs outrank env sources —
so `cls(**data)` in `from_yaml_file` / `from_split_yaml_files`
(`settings.py:187-215`) needs **no change**. Probe with the nested delimiter
enabled, init `agent.loop.max_iterations=5`, env
`SOOTHE_AGENT__LOOP__MAX_ITERATIONS=7` +
`SOOTHE_OBSERVABILITY__LOG_FILE_LEVEL=DEBUG` +
`SOOTHE_PERSISTENCE__DEFAULT_BACKEND=postgresql`: resolved
`max_iterations=5` (YAML wins) while `log_file_level=DEBUG` and
`default_backend=postgresql` (env fills keys YAML omits). The merge is **per leaf
key**, which matches the decision.

Consequences for the contract:

- Every synthesis step keeps the existing "only when the block is absent" guard
  (`if data.get("providers"): return data`), extended to `router_profiles`,
  `embedding_profile`, `classifier`, and `SOOTHE_PROVIDER_*`.
- Changing a YAML deployment means editing YAML; env is not a back door. The
  startup provenance log makes the winning source explicit per key.
- **One pre-existing exception needs a decision** (Open Question 3):
  `_apply_active_router_profile` reads `SOOTHE_ACTIVE_ROUTER_PROFILE` straight
  from `os.environ` and overrides the YAML value (`settings.py:440-457`).

### Seams

1. **New module** `packages/soothe/src/soothe/config/env_contract.py` — pure
   functions `synthesize(env) -> dict` plus an `ENV_KEYS` constant table and
   validators. Single source of truth reused by the config validator, `doctor`,
   and `setup`. No YAML writing, no network.
2. **`soothe/config/settings.py`** — replace `_bootstrap_providers_from_env`
   with `_apply_env_contract` (`mode="before"`), **gap-fill only**: synthesize
   providers / role→router profile / embedding profile / classifier provider
   exclusively for blocks the YAML payload does not define. A block YAML already
   provides is never mutated.
3. **`soothe/config/settings.py`** — add `env_nested_delimiter="__"`; keep
   `_reject_flat_router` / derived-field rejection intact (probe: they already
   fail loudly).
4. **New validation** — every `provider:model` spec in the active profile and
   `embedding_profile.model_role` must name a provider present in `providers`.
5. **`soothe-daemon/health/checks/`** — `env_contract` category: required keys
   present, provider references resolvable, classifier state, optional live
   model probe (existing `--live-llm`).
6. **`soothe-daemon/setup/`** — `soothed setup --print-env` emits the equivalent
   env set (the YAML-writing wizard stays the default).

## Verification Matrix

| Case | Expectation |
|---|---|
| `env -i` + `OPENAI_API_KEY` + `OPENAI_BASE_URL` + `SOOTHE_MODEL=openai:hy4-flash` | daemon `readiness=ready` **and a real turn completes** (today's failure is only the hardcoded `gpt-4o-mini`) |
| YAML wins over env | YAML `router_profiles` + env `SOOTHE_MODEL` → the YAML spec is used; likewise `embedding_profile` vs `SOOTHE_EMBEDDING_MODEL`, `providers` vs `SOOTHE_PROVIDER_*`, `classifier` vs `TYPESAFE_*` |
| Env gap-fills | YAML that omits `router_profiles` / `embedding_profile` / `classifier` → env contract supplies them; provenance log names `env` as the source |
| Per-leaf merge | init `agent.loop.max_iterations=5` + env `SOOTHE_AGENT__LOOP__MAX_ITERATIONS=7` → 5; a YAML-omitted `observability.log_file_level` still comes from env |
| Unknown provider spec | startup error naming the spec and the missing provider |
| `SOOTHE_MODEL` without prefix | startup error, no guessing |
| Classifier | `TYPESAFE_API_KEY` + `SOOTHE_CLASSIFIER__ENABLED=true` → `build_classifier` returns a TypeSafe classifier with resolved `base_url`/`api_key`/`model`/`timeout` (assert via mock) |
| Derived fields | `SOOTHE_EMBEDDING_DIMS` / `SOOTHE_ROUTER` still fail loudly |
| Regression | existing YAML users unchanged; JSON blobs still work; `SOOTHE_EMBEDDING_PROFILE` object form works, array form documented as invalid |
| Nested env | `SOOTHE_AGENT__LOOP__MAX_ITERATIONS`, `SOOTHE_OBSERVABILITY__LOG_FILE_LEVEL`, `SOOTHE_PERSISTENCE__DEFAULT_BACKEND` apply |

## Risks

- **Enabling `__` activates previously ignored vars.** Any `SOOTHE_*__*` already
  present in CI, `deploy/helm/soothe/values.yaml`, or compose files starts
  taking effect for keys the YAML does not define. Audit those surfaces before
  enabling it.
- **"YAML first" is per key, not per file — and must say so.** An operator who
  sets `SOOTHE_MODEL` next to an existing `nano.yml` gets no effect; the
  provenance log and the `doctor` category must state which source won instead of
  silently ignoring the variable.
- **One pre-existing env override survives**: `SOOTHE_ACTIVE_ROUTER_PROFILE` is
  read directly from `os.environ` in `_apply_active_router_profile`
  (`settings.py:440-457`) and beats YAML today. Keeping it is a deliberate
  exception to "YAML first"; aligning it would break deployments that switch
  profiles through env (Open Question 3).
- **Fail-loud on unknown providers** can break specs that intentionally rely on
  the implicit `openai/` fallback; the opt-out flag exists for exactly that.
- **Dotenv implicit sources** must be documented, or "env-only" claims stay
  inaccurate (`~/.soothe/.env` already injects `TYPESAFE_API_KEY`).
- **Repo rules**: this needs an `IG-XXX` in `.platonic/impl/` before
  implementation (Critical Rule 1), no keyword heuristics (Rule 9), docstrings
  (Rule 17), CHANGELOG entry (Rule 13), `./scripts/verify_finally.sh` green
  before commit (Rule 5).

## Slices

1. **Slice 1 — zero-breakage, highest value.** Env contract for role models,
   embedding, and classifier; provider-reference fail-loud; provenance log +
   `doctor` category. YAML still wins where it defines a block.
2. **Slice 2 — nested env + docs.** `env_nested_delimiter="__"`; fix the
   `SOOTHE_EMBEDDING_PROFILE` array examples; document dotenv sources and the
   full env contract table.
3. **Slice 3 — env-only ergonomics (optional).** `soothed setup --print-env`;
   a `doctor` hint when a contract key is set but shadowed by YAML. **No
   precedence flip** — YAML stays authoritative.

## Open Questions

1. Classifier enablement: explicit `SOOTHE_CLASSIFIER__ENABLED=true` (draft
   default) or "key present ⇒ enabled" with `=0` to disable?
2. Granularity of "YAML first": per leaf key / block (draft — matches the
   verified pydantic-settings merge) or whole file (any YAML present ⇒ the env
   contract is ignored entirely)?
3. `SOOTHE_ACTIVE_ROUTER_PROFILE`: keep today's env-over-YAML profile selector
   as a documented exception, or align it with YAML-first (breaking for
   deployments that switch profiles through env)?
4. Unknown provider: fail loud by default (draft) or keep the implicit
   `openai/` fallback and only warn?
5. Should `soothed setup` keep writing YAML by default, or switch to emitting
   env with YAML as an opt-in?

## Implementation (Slice 1) — 2026-12-17

Shipped in `5bc3f19d3` (`feat(config): synthesize providers and role models from env
contract`), with follow-ups in `a8cb3a1b0`:

- `packages/soothe/src/soothe/config/env_contract.py` (new) —
  `apply_env_contract` (gap-fill for providers / role models / embedding /
  classifier) and `validate_explicit_provider_refs` (fail-loud), plus the key
  constants and the provenance logging.
- `soothe/config/settings.py` — `_bootstrap_providers_from_env` replaced by
  `_apply_env_contract`, which gap-fills and then validates.
- `soothe-daemon/health/checks/config_check.py` — three new checks in the
  `configuration` category: `provider_references`, `classifier_backend`,
  `env_contract_keys`.
- `packages/soothe/tests/unit/config/test_env_contract.py` (new, 20 tests).
- Docs: `docs/wiki/configuration-guide/environment-variables.md` (contract table,
  corrected `SOOTHE_EMBEDDING_PROFILE` object form, corrected YAML > env priority
  chain); `CHANGELOG.md` Unreleased / Added.

Deviations from the draft, with reasons:

1. **The embedding width key is `SOOTHE_EMBEDDING_DIMENSIONS`, not
   `SOOTHE_EMBEDDING_DIMS`.** The latter maps to the removed top-level
   `embedding_dims` field and is rejected by `_reject_flat_router`. The width is
   required — never guessed — whenever `SOOTHE_EMBEDDING_MODEL` is set.
2. **Provider-reference validation is scoped.** It runs only when providers were
   configured explicitly (payload `providers` or `SOOTHE_PROVIDER_*`) and checks
   the active profile's role specs. An implicitly bootstrapped provider set keeps
   the litellm fallback, and `embedding_profile` is reported by `doctor` instead
   of failing the load — the repo's own fixtures pair an explicit provider list
   with the default embedding spec. An unscoped first attempt broke 16 existing
   config tests.
3. **The doctor checks live in the existing `configuration` category**, not a new
   `env_contract` category, to avoid touching the doctor runner registration.
4. **Provenance is a startup log** (`Env contract synthesized: …` at INFO,
   `Env contract key(s) ignored because the config payload already defines the
   block (YAML or a JSON SOOTHE_* blob takes precedence): …` at WARNING)
   plus the `env_contract_keys` doctor check; there is no per-key provenance
   object on the config instance.

Verification: `packages/soothe/tests/unit` 3742 passed / 16 skipped;
`packages/soothe-daemon/tests/unit/health` 34 passed; ruff check + format clean on
the touched files; an env-only `check_config` smoke reports all seven
configuration checks OK.

Not done (Slices 2–3): `env_nested_delimiter="__"` on `SootheConfig`,
`soothed setup --print-env`, and the decision on the
`SOOTHE_ACTIVE_ROUTER_PROFILE` exception.
