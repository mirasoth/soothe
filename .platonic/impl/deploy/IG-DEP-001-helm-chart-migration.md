# IG-DEP-001: Helm Chart Migration — Replace Docker Compose with a Single Chart

**Implementation Guide**: IG-DEP-001
**Title**: Migrate dev + production Docker Compose stacks to one Helm chart with dev/prod values overlays
**Status**: Implemented
**Created**: 2026-12-02
**Dependencies**: Rule 19 (Dead Code & Legacy Removal), Rule 13 (Changelog)
**Related**: `.platonic.yml` (deploy namespace)

---

## Problem

Soothe ships two Docker Compose stacks that duplicate deployment knowledge:

1. Root `docker-compose.yml` — dev `soothe-pgvector` (PostgreSQL 17 + pgvector on
   host port 6432) plus a `langfuse` profile containing six observability
   services (ClickHouse, Redis, MinIO, minio-init, worker, web).
2. `config/production/docker-compose.yml` — `soothe-pgvector` plus the
   `soothed` daemon (WebSocket/HTTP on 18765), with host bind mounts for
   `~/.soothe-prod` state, the workspace root, and `config/production/nano.yml`.

Compose is wired into nine root `Makefile` targets and ~50 references across
six deployment docs. There is no Helm chart anywhere in the repo, no CI
packaging step, and `deploy/.env` is a stale local file pointing at a
`deploy/docker-compose.yml` that does not exist.

The two stacks encode the same PostgreSQL image and tuning twice, use
host-bind mounts for persistent state (node-bound, not portable), and keep
provider API keys in a git-tracked `example.env` with shell substitution.

## Decision

### D1 — One chart, two overlays

A single chart at `deploy/helm/soothe/` with:

- `values.yaml` — shared defaults. Everything off by default except pgvector
  (so `helm install` is safe and deterministic).
- `values-dev.yaml` — pgvector published on NodePort 6432; Langfuse stack
  enabled; daemon disabled.
- `values-prod.yaml` — daemon enabled; Langfuse disabled; workspace/state
  PVCs; pgvector ClusterIP-only.
- `values-secrets.example.yaml` — placeholder-only template (real secrets
  file is gitignored).

One release per environment (`soothe-dev`, `soothe-prod`) in a matching
namespace. No separate charts, no umbrella composition.

### D2 — Persistence via PVCs with the default StorageClass

- pgvector: `StatefulSet` with a `volumeClaimTemplate` for
  `/var/lib/postgresql/data`, sized by `postgres.persistence.size`.
- daemon: two `PersistentVolumeClaim`s — state at `/var/lib/soothe` and
  workspaces at `/var/lib/soothe/workspaces`; `config/nano.yml` is a
  `ConfigMap` subpath mount on top of the state PVC.
- Langfuse ClickHouse / Redis / MinIO: `StatefulSet`s with
  `volumeClaimTemplate`s.

No `hostPath` and no `emptyDir` for data. `/dev/shm` for pgvector is an
`emptyDir` with `medium: Memory` (256 Mi), matching Compose `shm_size`.

### D3 — Config files keep a single source of truth

`config/develop/nano.yml` and `config/production/nano.yml` remain the only
copies of daemon config. The chart's `ConfigMap` template reads
`.Values.daemon.config.nanoYml`; the `Makefile` passes it with
`--set-file daemon.config.nanoYml=<env nano.yml>`. The template fails loudly
when the daemon is enabled but the value is empty — no silent empty config.

`config/develop/init-langfuse-db.sql` is small and static; it lives inline in
`values.yaml` under `langfuse.initSql` and is mounted only when Langfuse is
enabled.

### D4 — Secrets from values or an existing Secret

`.Values.secrets` is a free-form map rendered into `stringData` of one chart
Secret. `.Values.existingSecret` (top-level) short-circuits creation and all
workloads use that name via `envFrom.secretRef`. Production operators should
point `existingSecret` at an externally managed Secret; the local Makefile
passes provider keys from host env via `--set-string` for convenience.
No secret is committed to the chart.

### D5 — Component mapping

| Compose service | Chart resource | Enabled |
|---|---|---|
| `soothe-pgvector` (dev) | `StatefulSet` + `Service` (NodePort 6432) | both overlays |
| `soothe-pgvector` (prod) | `StatefulSet` + `Service` (ClusterIP) | prod overlay |
| `soothed` | `Deployment` + `Service` (18765) | prod overlay |
| `langfuse-clickhouse` | `StatefulSet` + `Service` | dev overlay |
| `langfuse-redis` | `StatefulSet` + `Service` | dev overlay |
| `langfuse-minio` | `StatefulSet` + `Service` | dev overlay |
| `langfuse-minio-init` | `Job` (retry loop until MinIO healthy) | dev overlay |
| `langfuse-worker` | `Deployment` | dev overlay |
| `langfuse-web` | `Deployment` + `Service` (NodePort 3300) | dev overlay |

Compose healthchecks become Kubernetes `livenessProbe`/`readinessProbe`
(`pg_isready`, `clickhouse-client`, `redis-cli`, MinIO `/minio/health/live`,
daemon `/healthz`). Compose `deploy.resources.limits.memory` becomes
container `resources.limits.memory`. `security_opt: no-new-privileges` becomes
`securityContext.allowPrivilegeEscalation: false`.

### D6 — Compose removal is a hard cut

Deleted: root `docker-compose.yml`, `config/production/docker-compose.yml`,
`config/production/example.env` (its keys move to the chart Secret template
and `values-secrets.example.yaml`). Removed from `Makefile`: `DOCKER_PROD_COMPOSE`,
`docker-dev-*`, `docker-prod-*`, `reset-the-world`, and their help lines.
Replaced with `helm-lint`, `helm-template`, `helm-dev-*`, `helm-prod-*`.

`deploy/.env` (gitignored local WIP) has its stale compose reference updated
to point at the chart.

All Compose commands in docs are replaced with the Helm/Makefile equivalents;
no compatibility shim or "legacy Compose" section is left behind.

### D7 — Verification

- `helm lint` both overlays.
- `helm template` both overlays; assert expected Kinds, no empty config,
  resource limits, PVCs, probes.
- `./scripts/verify_finally.sh` (no Python code changed, but the repo gate is
  mandatory before commit).
- No live cluster is available in this session (`kubectl` absent), so a real
  `helm install` is deferred to the operator.

## Consequences

- Operators need a Kubernetes cluster with a default StorageClass and Helm
  3+ (Helm 4 verified locally). `make helm-prod-up` replaces
  `make docker-prod-up`.
- Daemon state moves from `~/.soothe-prod` on the host to a PVC; migrating
  an existing Compose installation requires a one-time data copy (documented
  in `config/production/README.md`).
- Langfuse local UI is now a NodePort service (default 3300) rather than a
  Docker-published localhost port.
- Secrets are still in Helm release history when passed via `--set-string`;
  `existingSecret` is the recommended production path.
