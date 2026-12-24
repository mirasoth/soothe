---
title: "Environment Variables"
parent: Configuration Guide
grand_parent: Wiki
nav_order: 2
description: >-
  How Soothe consumes environment variables — the distinct mechanisms, what works today, and secrets management.
---

# Environment Variables

How Soothe consumes environment variables — the distinct mechanisms, what actually works today, and how to manage secrets safely.

## Five Mechanisms

Soothe reads the environment in several ways. Mixing them up is the most common config mistake:

1. **Env contract keys** — with no YAML, Soothe synthesizes providers, role models, embeddings, and the classifier backend from `OPENAI_*` / `ANTHROPIC_*` / `SOOTHE_MODEL*` / `SOOTHE_EMBEDDING_*` / `SOOTHE_PROVIDER_*` / `TYPESAFE_*` (see `soothe.config.env_contract`). Gap-fill only: a block the YAML defines is never overridden.

2. **Top-level `SOOTHE_*` overrides** — Pydantic `BaseSettings` with `env_prefix="SOOTHE_"` maps env vars onto **top-level** `SootheConfig` fields (`debug`, `active_router_profile`, etc.).

3. **JSON `SOOTHE_*` blobs** — list and nested-object fields (`providers`, `router_profiles`, `persistence`, `vector_stores`, …) must be passed as **JSON strings**. Dotted path env vars like `SOOTHE_ROUTER_DEFAULT` or `SOOTHE_PERSISTENCE_POSTGRES_BASE_DSN` are **not** supported on `SootheConfig` (no `env_nested_delimiter`).

4. **`${VAR}` interpolation in YAML** — before Pydantic validation, `_expand_env_in_config` replaces `${VAR}` tokens in YAML strings. Use this for secrets inside structured config files.

5. **`SOOTHE_DAEMON_*` (daemon server)** — separate model (`SootheDaemonConfig`) with prefix `SOOTHE_DAEMON_` and nested delimiter `__` (e.g. `SOOTHE_DAEMON_TRANSPORTS__WEBSOCKET__HOST`).

They fail differently: an unset top-level `SOOTHE_*` var falls back to YAML/defaults; an unresolved `${VAR}` in YAML stays literal and usually fails validation; a malformed JSON env var fails at startup with a Pydantic error.

## Zero-Config (No YAML)

Minimum to run the agent core or daemon:

```bash
export OPENAI_API_KEY=sk-...
soothed start --foreground   # or Docker — see [Quick Start](../getting-started/Quick-Start.md)
soothe "hello"
```

Bootstrap creates provider `openai` and applies the built-in **default** router profile (`openai:gpt-4o-mini`). Vector stores default to embedded `sqlite_vec`.

**OpenAI-compatible endpoints** (Qwen, OpenRouter, local vLLM):

```bash
export OPENAI_API_KEY=sk-...
export OPENAI_BASE_URL="https://your-provider-endpoint/v1"
export SOOTHE_ROUTER_PROFILES='[{"name":"default","router":{"default":"openai:qwen3.7-plus","fast":"openai:qwen3.7-plus","think":"openai:qwen3.7-plus"}}]'
export SOOTHE_EMBEDDING_PROFILE='{"model_role":"openai:text-embedding-3-small","embedding_dims":1536}'
```

Provider bootstrap names the provider `openai`; router targets must use the `openai:` prefix (e.g. `openai:qwen3.7-plus`), unless you define a named provider via `SOOTHE_PROVIDERS` JSON.

**Anthropic:**

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

To change the default model without YAML, use the role variables below — `SOOTHE_ROUTER_DEFAULT` does **not** exist.

### Env contract keys

Gap-fill only — **the config payload wins**: a key is ignored when the matching block is already defined (YAML, or a JSON `SOOTHE_*` env blob), and the shadowed key is logged at startup. `SOOTHE_MODEL*` role variables outrank the vendor-key (`OPENAI_API_KEY` / `ANTHROPIC_API_KEY`) default router.

Provider names declared through `SOOTHE_PROVIDER_<NAME>__*` are lowercased, and the provider part of every `provider:model` spec is lowercased before matching — write router and embedding targets in lowercase.

| Purpose | Variables | Notes |
|---------|-----------|-------|
| Role models | `SOOTHE_MODEL`, `SOOTHE_MODEL_FAST`, `SOOTHE_MODEL_THINK`, `SOOTHE_MODEL_IMAGE`, `SOOTHE_MODEL_OCR` | `provider:model`; `;`-separated pools allowed. `SOOTHE_MODEL` is required whenever any role variable is set |
| Embedding | `SOOTHE_EMBEDDING_MODEL`, `SOOTHE_EMBEDDING_DIMENSIONS` | The width is required and never guessed. `SOOTHE_EMBEDDING_DIMS` maps to the removed top-level key and fails loudly |
| Providers | `SOOTHE_PROVIDER_<NAME>__{TYPE,API_KEY,BASE_URL,MODELS,STREAMING,MAX_TOKENS,STREAM_TIMEOUT,MODEL,TIMEOUT_SECONDS,MAX_STATES_PER_REQUEST}` | Unknown field suffixes and invalid names fail loudly |
| Classifier | `SOOTHE_CLASSIFIER__ENABLED=true` plus `TYPESAFE_API_KEY` (optional `TYPESAFE_BASE_URL`, `TYPESAFE_MODEL`, `TYPESAFE_TIMEOUT_SECONDS`, `TYPESAFE_MAX_STATES`) | Explicit opt-in — a present key alone never enables the classifier |

```bash
export OPENAI_API_KEY=sk-...
export OPENAI_BASE_URL="https://your-provider-endpoint/v1"
export SOOTHE_MODEL=openai:qwen3.7-plus
export SOOTHE_MODEL_FAST=openai:qwen3.7-plus
export SOOTHE_EMBEDDING_MODEL=openai:text-embedding-3-small
export SOOTHE_EMBEDDING_DIMENSIONS=1536
```

**Provider references fail loudly.** When providers are configured explicitly (a YAML `providers` block or `SOOTHE_PROVIDER_*`) and the active router profile names a provider that does not exist, config load aborts instead of silently falling back to litellm defaults. Set `SOOTHE_ALLOW_IMPLICIT_PROVIDER=1` to keep the implicit fallback. `soothed doctor` reports unresolved role and embedding references.

## Top-Level `SOOTHE_*` (Agent Config)

These map directly and work as documented:

| YAML path | Env var | Notes |
|-----------|---------|-------|
| `debug` | `SOOTHE_DEBUG` | |
| `active_router_profile` | `SOOTHE_ACTIVE_ROUTER_PROFILE` | Also read inside `_apply_active_router_profile` |
| `tui_debug` | `SOOTHE_TUI_DEBUG` | |

```bash
export SOOTHE_DEBUG=true
export SOOTHE_ACTIVE_ROUTER_PROFILE=production   # profile must exist in YAML or SOOTHE_ROUTER_PROFILES
```

**Does not work via flat env vars:** nested paths such as `router.default`, `agent.loop.max_iterations`, `persistence.postgres_base_dsn`, `observability.langfuse.enabled`. Use JSON blobs, YAML, or CLI flags instead. The env contract keys above are the exception — they are read explicitly by `soothe.config.env_contract`, not by Pydantic.

## JSON `SOOTHE_*` (Nested / List Fields)

Pydantic Settings accepts JSON for complex fields. Prefix is still `SOOTHE_`.

| Field | Env var | Example |
|-------|---------|---------|
| `providers` | `SOOTHE_PROVIDERS` | `'[{"name":"openai","api_key":"sk-..."}]'` |
| `router_profiles` | `SOOTHE_ROUTER_PROFILES` | See [Router overrides](#router-overrides-env-only) |
| `embedding_profile` | `SOOTHE_EMBEDDING_PROFILE` | `'{"model_role":"openai:text-embedding-3-small","embedding_dims":1536}'` (a single object, not a list) |
| `persistence` | `SOOTHE_PERSISTENCE` | `'{"default_backend":"postgresql","postgres_base_dsn":"postgresql://..."}'` |
| `vector_stores` | `SOOTHE_VECTOR_STORES` | `'[{"name":"pgvector","provider_type":"pgvector"}]'` |
| `vector_store_router` | `SOOTHE_VECTOR_STORE_ROUTER` | `'{"default":"pgvector:soothe_default"}'` |

```bash
export SOOTHE_PERSISTENCE='{"default_backend":"postgresql","postgres_base_dsn":"postgresql://postgres:postgres@localhost:5432"}'
export SOOTHE_VECTOR_STORES='[{"name":"pgvector","provider_type":"pgvector"}]'
export SOOTHE_VECTOR_STORE_ROUTER='{"default":"pgvector:soothe_default"}'
```

Quote carefully in shell and Helm values — single quotes around the JSON are safest.

### Router overrides (env-only)

`router` on `SootheConfig` is **`init=False`**: it is computed from `router_profiles` + `active_router_profile`. Individual `SOOTHE_ROUTER_*` variables do not exist — use the `SOOTHE_MODEL*` contract keys (gap-fill, only when YAML defines no `router_profiles`) or replace `SOOTHE_ROUTER_PROFILES`.

**Replace the profile list (no YAML):**

```bash
# OpenAI-compatible via OPENAI_* bootstrap (provider name "openai")
export SOOTHE_ROUTER_PROFILES='[{"name":"default","router":{"default":"openai:qwen3.7-plus","fast":"openai:qwen3.7-plus","think":"openai:qwen3.7-plus"}}]'
export SOOTHE_EMBEDDING_PROFILE='{"model_role":"openai:text-embedding-3-small","embedding_dims":1536}'
```

Generic OpenAI example:

```bash
export SOOTHE_ROUTER_PROFILES='[{"name":"default","router":{"default":"openai:gpt-4o","think":"openai:gpt-4o"}}]'
export SOOTHE_EMBEDDING_PROFILE='{"model_role":"openai:text-embedding-3-small","embedding_dims":1536}'
```

**Switch a named profile** (profiles defined in YAML or via `SOOTHE_ROUTER_PROFILES`):

```bash
export SOOTHE_ACTIVE_ROUTER_PROFILE=production
```

## `SOOTHE_DAEMON_*` (Daemon Server)

Daemon transport, concurrency, and paths use prefix `SOOTHE_DAEMON_` and nested delimiter `__`:

| YAML path (`daemon.yml`) | Env var |
|--------------------------|---------|
| `transports.websocket.host` | `SOOTHE_DAEMON_TRANSPORTS__WEBSOCKET__HOST` |
| `thread_pool.request_timeout_seconds` | `SOOTHE_DAEMON_THREAD_POOL__REQUEST_TIMEOUT_SECONDS` |
| `worker_pool.request_timeout_seconds` | `SOOTHE_DAEMON_WORKER_POOL__REQUEST_TIMEOUT_SECONDS` |
| `soothe_config_path` | `SOOTHE_DAEMON_SOOTHE_CONFIG_PATH` |
| `memory_profiling.enabled` | `SOOTHE_DAEMON_MEMORY_PROFILING__ENABLED` |

The production Docker image sets `SOOTHE_DAEMON_TRANSPORTS__WEBSOCKET__HOST=0.0.0.0`. WebSocket is the sole transport; HTTP REST was removed in 0.6.x.

If `soothe_config_path` points to a missing file, the daemon loads agent defaults (zero-config bootstrap). Do **not** mount a config file when running env-only.

## `${VAR}` Interpolation (YAML)

Write placeholders in YAML; Soothe resolves them at load time:

```yaml
providers:
  - name: openai
    api_key: ${OPENAI_API_KEY}
persistence:
  postgres_base_dsn: ${POSTGRES_DSN}
```

Behaviors (`config/env.py`):

- **Works anywhere in a string:** `${HOME}/workspaces`, `${VAR1}/${VAR2}`.
- **Unresolved vars stay literal** — usually fails validation or skips the provider.
- **Pattern:** `\$\{(\w+)\}` only (word characters; no `$VAR` POSIX form).

Production Helm deployments often use `${SOOTHE_POSTGRES_BASE_DSN}` inside the mounted agent config — that is interpolation into the file, not a `SOOTHE_*` field override.

## Provider & Tool Keys (No Prefix)

Not `SOOTHE_*` — used by zero-config bootstrap, `${VAR}` in YAML, or LangChain directly:

| Variable | Used for |
|----------|----------|
| `OPENAI_API_KEY`, `OPENAI_BASE_URL` | OpenAI / OpenAI-compatible APIs (Qwen/DashScope, OpenRouter, etc.) |
| `ANTHROPIC_API_KEY` | Anthropic |
| `OPENROUTER_API_KEY` | OpenRouter |
| `TAVILY_API_KEY`, `SERPER_API_KEY`, `JINA_API_KEY` | Web search |
| `DEEPXIV_API_KEY`, `DEEPXIV_TOKEN` | Academic search |
| `GITHUB_TOKEN`, `GITHUB_MCP_TOKEN`, `LINEAR_MCP_TOKEN` | MCP auth |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` | Tracing |
| `POSTGRES_DSN`, `POSTGRES_VECTOR_DSN`, … | Storage (via `${...}` in YAML) |

## Path & Runtime Vars

| Variable | Purpose |
|----------|---------|
| `SOOTHE_HOME` | Base dir (default `~/.soothe`; `/var/lib/soothe` in Docker) |
| `SOOTHE_DATA_DIR` | Data dir for databases, job artifacts, history (default: `$SOOTHE_HOME/data`; `/var/lib/soothe/data` in Docker) |
| `SOOTHE_CONFIG_FILE` | Override agent config path (CLI `--config` wins first) |
| `SOOTHE_JWT_KEY` | Identity JWT signing key |
| `SOOTHE_WORKSPACE` | Daemon fallback workspace (`resolve_daemon_workspace`); also used in tests |

## CLI env vars (`SOOTHE_CLI_*`)

| Variable | Purpose |
|----------|---------|
| `SOOTHE_CLI_OMIT_WORKSPACE` | Optional `1`/`true`: omit `workspace` on `loop_new` (default: send `cwd`) |
| `SOOTHE_CLI_SHOW_SPRITE` | Show the TUI thinking-row slime duet: `1`/`true`/`yes`/`on` shows, `0`/`false`/`no`/`off` hides (default: shown). `--sprite`/`--no-sprite` wins |
| `SOOTHE_CLI_WORKSPACE` | Override project path sent to daemon (default: cwd); `none`/`-`/`omit` omits workspace |

Agent config (JSON or YAML) for Docker path mapping:

| Variable / YAML | Purpose |
|-----------------|---------|
| `SOOTHE_WORKSPACE_MOUNT` | JSON: `{"host_root":"/Users/you/Workspace","container_root":"/var/lib/soothe/workspaces"}` |
| `SOOTHE_WORKSPACE_HOST_ROOT` | Host workspace bind-mount source for a locally run Docker daemon (default: `$HOME`; optional override) |
| `workspace_mount.host_root` | Host prefix of CLI project paths (RFC-621) |
| `workspace_mount.container_root` | In-container mount point (must match Docker `-v` target) |

## Priority & Override Chains

Resolution order, highest to lowest:

1. **CLI args** (`--config`, `--debug`, daemon `--soothe-config`)
2. **YAML file** (with `${VAR}` already interpolated)
3. **Env contract + top-level / JSON `SOOTHE_*` env vars** — gap-fill only; a block the payload already defines (YAML or a JSON `SOOTHE_*` blob) wins
4. **Pydantic model defaults** (+ zero-config provider bootstrap)

YAML beats env because the YAML payload is passed as init kwargs, which outrank Pydantic's env source (verified per leaf key, nested fields included). One deliberate exception: `SOOTHE_ACTIVE_ROUTER_PROFILE` is read directly in `_apply_active_router_profile` and overrides the YAML profile selection.

After load, `_apply_active_router_profile` copies the selected profile into derived `router`, while `_apply_embedding_profile` resolves `embedding_model` and `embedding_dims` from `embedding_profile`.

## Docker (Env-Only, No Config File)

**OpenAI-compatible provider + `qwen3.7-plus`:**

```bash
export OPENAI_API_KEY=sk-...
export OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
export SOOTHE_ROUTER_PROFILES='[{"name":"default","router":{"default":"openai:qwen3.7-plus","fast":"openai:qwen3.7-plus","think":"openai:qwen3.7-plus"}}]'
export SOOTHE_EMBEDDING_PROFILE='{"model_role":"openai:text-embedding-3-small","embedding_dims":1536}'

docker run --rm -d --name soothed \
  -p 8765:8765 \
  -e OPENAI_API_KEY \
  -e OPENAI_BASE_URL \
  -e SOOTHE_ROUTER_PROFILES \
  -e SOOTHE_EMBEDDING_PROFILE \
  -v soothe-data:/var/lib/soothe \
  registry.cn-hangzhou.aliyuncs.com/lacogito/soothed:latest
```

Postgres sidecar + persistence without YAML:

```bash
-e SOOTHE_PERSISTENCE='{"default_backend":"postgresql","postgres_base_dsn":"postgresql://postgres:postgres@soothe-pgvector:5432"}' \
-e SOOTHE_VECTOR_STORES='[{"name":"pgvector","provider_type":"pgvector"}]' \
-e SOOTHE_VECTOR_STORE_ROUTER='{"default":"pgvector:soothe_default"}'
```

Image: `registry.cn-hangzhou.aliyuncs.com/lacogito/soothed:latest` (or a pinned tag). Health: `curl http://127.0.0.1:8765/healthz`.

### Host CLI + Docker daemon: workspace mount (RFC-621)

Use this when the CLI runs on the host and the daemon runs in Docker **and** you want file/shell tools to touch your local repo.

**Three pieces must align:**

| Piece | Example |
|-------|---------|
| Docker bind mount | `-v /Users/you/Workspace:/var/lib/soothe/workspaces` |
| `workspace_mount.host_root` | `/Users/you/Workspace` (must be a prefix of CLI `cwd`) |
| `workspace_mount.container_root` | `/var/lib/soothe/workspaces` (same as mount target in container) |

**Env-only (no config file):**

```bash
export OPENAI_API_KEY=sk-...
export OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
export CONTAINER_WS=/var/lib/soothe/workspaces
export SOOTHE_ROUTER_PROFILES='[{"name":"default","router":{"default":"openai:qwen3.7-plus","fast":"openai:qwen3.7-plus","think":"openai:qwen3.7-plus"}}]'
export SOOTHE_EMBEDDING_PROFILE='{"model_role":"openai:text-embedding-3-small","embedding_dims":1536}'

docker run --rm -d --name soothed \
  -p 8765:8765 \
  -e OPENAI_API_KEY \
  -e OPENAI_BASE_URL \
  -e SOOTHE_ROUTER_PROFILES \
  -e SOOTHE_EMBEDDING_PROFILE \
  -e SOOTHE_WORKSPACE_MOUNT="{\"host_root\":\"$HOME\",\"container_root\":\"$CONTAINER_WS\"}" \
  -v soothe-data:/var/lib/soothe \
  -v "$HOME:$CONTAINER_WS" \
  registry.cn-hangzhou.aliyuncs.com/lacogito/soothed:latest

cd ~/soothe && soothe
```

Path translation: CLI sends `/Users/chenxm/Workspace/soothe` → daemon uses `/var/lib/soothe/workspaces/soothe`.

**With YAML** (Helm / `config/production/nano.yml`): same mapping under
`workspace_mount:` in the agent config, which the chart mounts from a ConfigMap
via `--set-file`. In the Helm deployment the daemon's workspaces live on the
`soothe-daemon-workspaces` PVC rather than a host bind mount; only a locally run
Docker daemon binds `$HOME` by default
(`${SOOTHE_WORKSPACE_HOST_ROOT:-${HOME}}:/var/lib/soothe/workspaces`). Override
`SOOTHE_WORKSPACE_HOST_ROOT` when projects live outside `$HOME`.

**Rules:**

- `host_root` must be a **parent directory** of every project you `cd` into before running `soothe`.
- Do **not** set `SOOTHE_CLI_OMIT_WORKSPACE` when using a mount — the CLI must send host `cwd` for RFC-621 mapping.
- If you see `Client workspace does not exist`, the bind mount or `host_root` does not match your paths (or `workspace_mount` is unset).

### Host CLI + Docker daemon: chat-only (no mount)

When the daemon has **no** workspace volume and **no** `workspace_mount`, the CLI may still send host `cwd`. The daemon detects that the path is absent on the container filesystem and uses `$SOOTHE_HOME/data/workspaces/...` automatically — **`SOOTHE_CLI_OMIT_WORKSPACE` is not required**.

Optionally set `SOOTHE_CLI_OMIT_WORKSPACE=1` to omit `workspace` on the wire (slightly cleaner handshake; same runtime layout).

## Per-Environment Setup

Keep **structure** in YAML (or JSON env for headless Docker); keep **secrets** in the environment.

**Development:**

```bash
export OPENAI_API_KEY=sk-dev-...
export SOOTHE_DEBUG=true
# optional: export SOOTHE_CONFIG_FILE=~/.soothe/config.dev.yml
```

**Production / CI:** provider keys via secret manager; Postgres via YAML + `${POSTGRES_DSN}` or `SOOTHE_PERSISTENCE` JSON; Langfuse via `${LANGFUSE_*}` in YAML.

**Testing:**

```bash
export SOOTHE_PERSISTENCE='{"default_backend":"sqlite"}'
# observability flags: set in YAML or use JSON SOOTHE_OBSERVABILITY='{"langfuse":{"enabled":false}}'
```

## Secret Hygiene

- Never commit resolved secrets — use `${VAR}` in YAML, or keep plain values only in local untracked overlays / `$SOOTHE_HOME/.env`.
- Rotate by updating env and restarting; no config edit needed for interpolated keys.
- Verify: `env | grep -E 'SOOTHE|OPENAI|ANTHROPIC'`.

## Sensitive values

Sensitive YAML fields accept **either** a plain string **or** `${ENV_VAR}` (expanded at load via `_expand_env_in_config`). Templates ship with conventional placeholders; operators may replace them with literals in a private config copy.

| YAML path | Conventional env | Notes |
|-----------|------------------|-------|
| `providers[].api_key` | `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, … | Also zero-config when `providers` is empty |
| `persistence.postgres_base_dsn` | `SOOTHE_POSTGRES_BASE_DSN` | Unresolved placeholder treated as unset at DSN resolve |
| `persistence.soothe_postgres_dsn` | `SOOTHE_POSTGRES_DSN` | Used when base DSN is unset/unresolved |
| `observability.langfuse.public_key` / `secret_key` / `host` | `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_HOST` | Unresolved/`null` also reads env at Langfuse init |
| `tools.deepxiv.token` | `DEEPXIV_API_KEY` / `DEEPXIV_TOKEN` | Unresolved/`null` falls back to env |
| `vector_stores[].dsn` / `api_key` / `url` | (operator-chosen) | Plain or `${ENV}` |
| `agent.rail.notify.sinks.email.smtp_username` | `SOOTHE_SMTP_USERNAME` | Host overlay (`soothe.yml`) |
| `agent.rail.notify.sinks.email.smtp_password` | `SOOTHE_SMTP_PASSWORD` | Host overlay |
| `agent.rail.notify.sinks.feishu.app_id` | `FEISHU_APP_ID` | Host overlay |
| `agent.rail.notify.sinks.feishu.app_secret` | `FEISHU_APP_SECRET` | Host overlay |
| `identity.tokens.jwt_signing_key` | `SOOTHE_JWT_KEY` | Daemon; dedicated env fallback when YAML is null |

```yaml
# Env (recommended for shared templates)
smtp_password: "${SOOTHE_SMTP_PASSWORD}"

# Or plain (private/local config only)
smtp_password: "hunter2"
```

## Troubleshooting

**Variable not applied?**

1. Top-level field? Must match exactly (`SOOTHE_DEBUG`, not `SOOTHE_DEBUG_MODE`).
2. Nested field? Use JSON (`SOOTHE_PERSISTENCE`, `SOOTHE_ROUTER_PROFILES`, `SOOTHE_EMBEDDING_PROFILE`) or YAML — not `SOOTHE_FOO_BAR_BAZ` dotted paths.
3. Router model unchanged? `SOOTHE_ROUTER_DEFAULT` does not exist; use `SOOTHE_MODEL` / `SOOTHE_MODEL_*` (ignored when YAML defines `router_profiles` — look for the startup "Env contract key(s) ignored" warning), `SOOTHE_ROUTER_PROFILES`, or YAML `router_profiles`.
4. Daemon transport? Use `SOOTHE_DAEMON_*` with `__` nesting.
5. Shell exported the var? `source ~/.zshrc` or restart the daemon container.

**Debug resolved config:**

```bash
soothe --debug "test"
soothed doctor
```

## See Also

- [Common Patterns](common-patterns.md) — zero-config and production recipes
- [YAML Reference](yaml-reference.md) — `router_profiles` schema
- [Daemon Setup](../deployment/production-setup.md) — full stack deploy
- Source: `packages/soothe/src/soothe/config/settings.py`, `packages/soothe-daemon/src/soothe_daemon/config/settings.py`
