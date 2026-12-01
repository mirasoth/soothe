# Soothe Production Deployment

PostgreSQL + pgvector + soothed daemon.

## Quick Start

```bash
cd config/production
vim example.env   # Set API keys
mkdir -p "$HOME/.soothe-prod/data" "$HOME/.soothe-prod/logs" "$HOME/.soothe-prod/config"
docker compose up -d
```

Or from repo root: `make docker-prod-up` (creates dirs automatically).

**Colima**: If `chown .../.soothe-prod/logs: permission denied`, create the dirs on the host first.

## Environment Variables

All vars in `example.env` are auto-imported into the container via `env_file`.

Required: `DASHSCOPE_BASE_URL`, `DASHSCOPE_API_KEY`, `DS1`..`DS16` `_BASE_URL`/`_API_KEY`

Optional: `TAVILY_API_KEY`, `SOOTHE_WORKSPACE_HOST_ROOT`, `SOOTHE_DEBUG`

> Workspace sync (S3-backed workspaces) is **not wired into the daemon** —
> it is a host-side capability driven through
> `soothe.workspace.sync.TurnScopedWorkspaces`. `loop_new` requests carrying an
> `s3://` workspace or `workspace_sync_source` are rejected with
> `WORKSPACE_RESOLUTION_FAILED`.

## Sandbox (os_sandbox, default on)

`nano.yml` enables the `os_sandbox` backend for every agent build
(fail-loud — no host fallback). Tier selection on Linux is `auto`:

| Runtime | Tier engaged | Posture |
|---|---|---|
| userns + mount-ns permitted (bwrap installed) | bubblewrap + seccomp, netns off | `full` |
| Docker default seccomp / blocked userns | Landlock (`allow_degraded: true`) | `subprocess_only` |
| neither available | construction error — the daemon refuses to run unsandboxed | — |

The Landlock tier confines **writes** to the workspace + scratch
(file-access denial only; no network/process isolation). The full bwrap
tier applies a seccomp deny-list and is structurally loopback-only on the
network (`--unshare-net`; the netns boundary decides egress). Network
tiers are configured by the `os_sandbox.network` key (RFC-CORE-012): on
bwrap/Landlock the key stays omitted (explicit configs error loudly);
on the macOS Seatbelt tier the default is public-only with loopback
denied.

To enable the full tier on Docker, the runtime must allow user/mount
namespaces (e.g. `security_opt: [seccomp=unconfined]` on capable hosts) —
verify with a `loop_new` smoke and the build log's "Sandbox posture" line.

## Architecture

```
soothe-pgvector (PostgreSQL 17 + pgvector)
├── soothe_checkpoints   → LangGraph state
├── soothe_metadata      → Thread metadata
├── soothe_vectors       → Embeddings
└── soothe_memory        → Long-term memory

soothed (daemon)
└── Port 18765 (WebSocket/HTTP)
```

All services localhost-only. PostgreSQL default credentials (postgres/postgres).

## Operations

| Action | Command |
|--------|---------|
| Status | `docker compose ps` |
| Logs | `docker compose logs soothed` |
| Connect DB | `docker compose exec soothe-pgvector psql -U postgres` |
| Backup | `docker compose exec soothe-pgvector pg_dumpall -U postgres > backup.sql` |
| Stop | `docker compose down` |
| Clean restart | `docker compose down -v && docker compose up -d` |

## Security

- API keys in `example.env` (git-tracked, values from host shell env)
- Localhost binding only
- Docker network isolation
- `os_sandbox` on by default; `security` denies paths outside the workspace
