---
title: "Scaling Strategies"
parent: Deployment
grand_parent: Wiki
nav_order: 4
description: >-
  Guide for scaling Soothe deployments from single-node to large-scale production with Kubernetes and performance tuning.
---

# Scaling Strategies

Guide for scaling Soothe deployments from single-node to large-scale production.

## Scaling Tiers

### Tier 1: Single Node (<50 concurrent threads)

- **Architecture**: Helm chart (single-node values), single PostgreSQL instance
- **Limits**: ~50 concurrent threads, ~10 parallel goals
- **Reference**: [Production Setup](production-setup.md)

### Tier 2: Vertical Scale (<200 concurrent threads)

- **Architecture**: one daemon node with larger pools + PostgreSQL primary
- **Limits**: ~200 concurrent threads, ~30 parallel goals
- **Why not multi-node**: live turn state is process-local — see [Horizontal Scaling](#horizontal-scaling-what-is-and-is-not-shared)

### Tier 3: Sharded Loops (<1000 concurrent threads)

- **Architecture**: several independent daemons, each owning a disjoint set of loops, with per-loop endpoint affinity
- **Limits**: bounded by per-node pools; there is no shared coordinator (no Redis/broker in the daemon)
- **See below**: Horizontal scaling section

## Horizontal Scaling: What Is and Is Not Shared

A Soothe daemon keeps **live turn state in process memory**. Only durable
persistence is shared between replicas:

| State | Where it lives | Shared across replicas? |
|---|---|---|
| Checkpoints, loop metadata, card ledger | PostgreSQL | Yes |
| Loop outbound event-seq counters | PostgreSQL (`set_meta`) | Yes |
| Cron job rows | SQLite (default) or PostgreSQL | Yes — but see the cron caveat |
| Live event bus (topic pub/sub) | Process memory | **No** |
| Stream replay buffer (`stream_resume`, 512 frames × 64 loops) | Process memory | **No** |
| Turn admission / ownership (`_loops_with_active_query`, `_active_runners`) | Process memory | **No** |
| Async cancel orchestration | Process memory | **No** |

Consequences for a round-robin multi-node deployment:

1. **Live streaming breaks.** A client that reconnects to a different replica receives no frames for a running turn, and `stream_resume` answers `gap=true` because that replica's buffer never saw the frames.
2. **Turn admission is per process.** Two replicas can both admit a turn for the same loop — there is no cross-process single-flight — so one loop can run two turns concurrently and emit interleaved frames.
3. **Cancel only reaches the owning replica.** A `cancel` routed elsewhere returns without effect.
4. **Cron double-fires.** Every replica ticks `get_due_jobs` against the shared store and dispatches the same due job, producing duplicate turns. Enable cron on exactly one replica.

### Supported topologies

- **Single daemon (recommended).** Scale vertically: bigger pools, more CPU/RAM, PostgreSQL primary + read replicas.
- **Sharded daemons.** N daemons, each owning a disjoint set of loops. The client must pin each loop to its owning daemon endpoint; plain load-balancer round-robin is unsafe. A loop does not migrate between daemons without a restart, which is recovered by auto-resume plus card-ledger replay.

Reattach is safe across replicas for **history**: `loop_history_fetch` reads durable card-ledger state, so a client may always reattach to any replica for history. Only the **live tail** requires the owning replica.

### Load Balancer Configuration (nginx)

Only use an LB when the client can supply a per-loop shard key. Hash on that
key — never round-robin:

```nginx
upstream soothe_daemons {
    # Client sets a `soothe_shard` cookie naming the daemon that owns its loop.
    hash $cookie_soothe_shard consistent;
    server soothe-node1:8765;
    server soothe-node2:8765;
    server soothe-node3:8765;
}

server {
    listen 443 ssl;
    location /ws {
        proxy_pass http://soothe_daemons;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
```

### PostgreSQL Scaling

**Primary-replica setup**:

```yaml
# Kubernetes: PostgreSQL primary + read replica (excerpt)
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: soothe-pgvector-primary
spec:
  serviceName: soothe-pgvector
  replicas: 1
  template:
    spec:
      containers:
        - name: postgres
          image: pgvector:pg17
          env:
            - name: POSTGRES_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: soothe-secrets
                  key: POSTGRES_PASSWORD
          command: ["postgres", "-c", "max_connections=300"]
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: soothe-pgvector-replica
spec:
  serviceName: soothe-pgvector
  replicas: 1
  template:
    spec:
      containers:
        - name: postgres
          image: pgvector:pg17
          command:
            - postgres
            - -c
            - primary_conninfo=host=soothe-pgvector-primary port=5432 user=postgres
            - -c
            - standby_mode=on
```

**Connection pooling**:
```yaml
persistence:
  postgres:
    pool_min_size: 16
    checkpoints_pool_size: 48
    metadata_pool_size: 48
    vectors_pool_size: 48
```

### Daemon Node Configuration

Each node needs the same workspace mount, and **exactly one node may run the
cron scheduler** (see the cron caveat above):

```yaml
# Node 1: workspace mapping
workspace_mount:
  host_root: /mnt/shared/workspace
  container_root: /var/lib/soothe/workspaces

# Node 2: same shared workspace
workspace_mount:
  host_root: /mnt/shared/workspace
  container_root: /var/lib/soothe/workspaces
```

**Concurrency tuning**:
```yaml
# daemon.yml — loop runner pool (per node)
loop_runner:
  thread_pool:
    max_pool_size: 32       # Concurrent loops per node

# nano.yml — in-loop parallelism
agent:
  loop:
    concurrency:
      max_parallel_tools: 30
    llm_rate_limit:
      concurrent_limit: 20
```

## Kubernetes Deployment

### Namespace and Secrets

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: soothe-production
---
apiVersion: v1
kind: Secret
metadata:
  name: soothe-secrets
  namespace: soothe-production
type: Opaque
data:
  openai-api-key: <base64>
  postgres-password: <base64>
```

### PostgreSQL StatefulSet

```yaml
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: soothe-postgres
  namespace: soothe-production
spec:
  serviceName: soothe-postgres
  replicas: 3  # Primary + 2 replicas
  selector:
    matchLabels:
      app: soothe-postgres
  template:
    metadata:
      labels:
        app: soothe-postgres
    spec:
      containers:
      - name: postgres
        image: pgvector:pg17
        env:
        - name: POSTGRES_PASSWORD
          valueFrom:
            secretKeyRef:
              name: soothe-secrets
              key: postgres-password
        ports:
        - containerPort: 5432
        volumeMounts:
        - name: postgres-data
          mountPath: /var/lib/postgresql/data
  volumeClaimTemplates:
  - metadata:
      name: postgres-data
    spec:
      accessModes: ["ReadWriteOnce"]
      resources:
        requests:
          storage: 100Gi
```

### Soothe Daemon Deployment

Run **one** daemon replica per shard. Live turn state (event bus, stream replay
buffer, turn admission) is process-local, so additional replicas of the same
Deployment do not share a running turn — see
[Horizontal Scaling](#horizontal-scaling-what-is-and-is-not-shared).

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: soothe-daemon
  namespace: soothe-production
spec:
  replicas: 1
  selector:
    matchLabels:
      app: soothe-daemon
  template:
    metadata:
      labels:
        app: soothe-daemon
    spec:
      containers:
      - name: soothed
        image: soothed:latest
        env:
        - name: OPENAI_API_KEY
          valueFrom:
            secretKeyRef:
              name: soothe-secrets
              key: openai-api-key
        - name: SOOTHE_POSTGRES_BASE_DSN
          value: "postgresql://postgres:$(POSTGRES_PASSWORD)@soothe-postgres-0:5432"
        ports:
        - containerPort: 8765
        volumeMounts:
        - name: workspace
          mountPath: /var/lib/soothe/workspaces
        - name: config
          mountPath: /var/lib/soothe/config
      volumes:
      - name: workspace
        persistentVolumeClaim:
          claimName: workspace-pvc
      - name: config
        configMap:
          name: soothe-config
```

### Horizontal Pod Autoscaler

> **Do not autoscale the daemon on CPU.** New replicas cannot pick up a running
> turn (process-local event bus, replay buffer, and admission), and every
> replica would also tick the shared cron store. Scale the daemon vertically, or
> add shards with explicit per-loop affinity.

```yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: soothe-daemon-hpa
  namespace: soothe-production
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: soothe-daemon
  minReplicas: 1
  maxReplicas: 1
  metrics:
  - type: Resource
    resource:
      name: cpu
      target:
        type: Utilization
        averageUtilization: 70
  - type: Resource
    resource:
      name: memory
      target:
        type: Utilization
        averageUtilization: 80
```

### Service and Ingress

```yaml
apiVersion: v1
kind: Service
metadata:
  name: soothe-daemon-service
  namespace: soothe-production
spec:
  selector:
    app: soothe-daemon
  ports:
  - port: 8765
    targetPort: 8765
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: soothe-ingress
  namespace: soothe-production
  annotations:
    nginx.ingress.kubernetes.io/rewrite-target: /
spec:
  tls:
  - hosts:
    - soothe.your-domain.com
    secretName: soothe-tls
  rules:
  - host: soothe.your-domain.com
    http:
      paths:
      - path: /ws
        pathType: Prefix
        backend:
          service:
            name: soothe-daemon-service
            port:
              number: 8765
```

## Performance Tuning

### PostgreSQL Optimization

```sql
-- PostgreSQL configuration
ALTER SYSTEM SET max_connections = 300;
ALTER SYSTEM SET shared_buffers = '1GB';
ALTER SYSTEM SET work_mem = '64MB';
ALTER SYSTEM SET effective_cache_size = '3GB';
ALTER SYSTEM SET random_page_cost = 1.1;  -- For SSDs
ALTER SYSTEM SET effective_io_concurrency = 200;
```

**pgvector optimization**:
```sql
-- HNSW index for fast vector search
CREATE INDEX ON soothe_embeddings USING hnsw (embedding vector_cosine_ops)
WITH (m = 16, ef_construction = 64);

-- IVFFlat for larger datasets
CREATE INDEX ON soothe_embeddings USING ivfflat (embedding vector_cosine_ops)
WITH (lists = 100);
```

### Daemon Pool Sizing

```yaml
persistence:
  postgres:
    pool_min_size: 16              # Warm connections
    checkpoints_pool_size: 48      # LangGraph + StrangeLoop checkpoints
    metadata_pool_size: 24
    vectors_pool_size: 24
  
agent:
  loop:
    concurrency:
      max_parallel_tools: 30  # Tool call parallelism
    llm_rate_limit:
      concurrent_limit: 20    # LLM API concurrency
      rpm_limit: 500          # Requests per minute
```

**Pool sizing formula**:
- `persistence.postgres.pool_min_size`: 4 × number of nodes
- `persistence.postgres.checkpoints_pool_size`: 24 × number of nodes
- `loop_runner.thread_pool.max_pool_size` (per node): CPU cores × 2

### LLM Rate Limiting

**Provider-specific limits**:

```yaml
agent:
  loop:
    llm_rate_limit:
      rpm_limit: 500              # OpenAI limit
      concurrent_limit: 20        # Max concurrent API calls
      
      # Adaptive timeouts for rate limit handling
      call_timeout_seconds: 600
      retry_on_timeout: true
      max_timeout_retries: 10
```

**Provider rate limits** (reference):
- OpenAI: 500 RPM (Tier 1), 5000 RPM (Tier 2)
- Anthropic: 1000 RPM default
- DashScope: 60 RPM (free), 600 RPM (paid)

## Capacity Planning

### Thread Capacity Estimation

**Formula**: Max concurrent threads = `loop_runner.thread_pool.max_pool_size` × shards
(each shard owns a disjoint set of loops)

**Example**:
- 1 shard × 32 pooled threads = 32 concurrent threads
- 3 shards × 32 pooled threads = 96 concurrent threads, if the client pins each loop to its shard

**Database capacity**:
- PostgreSQL: 300 max_connections recommended
- Each thread: 2-3 database connections (checkpointer + metadata)

### Memory Estimation

**Per-thread memory**: ~50 MB (StrangeLoop state + LLM context)

**Total memory**: Threads × 50 MB + Base daemon memory

**Example**:
- 100 threads × 50 MB = 5 GB
- Base daemon: 500 MB
- Total: 5.5 GB per node

**Recommendation**: 8 GB RAM per node for 100 threads

### CPU Estimation

**Per-thread CPU**: 0.5-1.0 cores (LLM reasoning)

**Total CPU**: Threads × 0.5 cores

**Example**:
- 100 threads × 0.5 cores = 50 cores total
- 3 nodes: 17 cores per node

**Recommendation**: 8-16 cores per node

### Storage Estimation

**Thread storage**: ~1-5 MB per thread (checkpoints + metadata)

**Vector storage**: Embedding size × vectors

**Example** (1000 threads, 1 year retention):
- Threads: 1000 × 5 MB = 5 GB
- Checkpoints: 1000 × 10 MB = 10 GB
- Vectors: 100K vectors × 1536 dims × 4 bytes = 600 MB

**Recommendation**: 100 GB PostgreSQL storage, expandable

## Scaling Triggers

### When to Scale Up

**Indicators**:
- CPU utilization > 70% sustained
- Memory utilization > 80%
- PostgreSQL connection pool exhausted
- Thread queue depth > 20
- LLM rate limit errors frequent

**Actions**:
1. Scale the daemon vertically (CPU/RAM/pool sizes)
2. Increase PostgreSQL replicas
3. Tune pool sizes
4. Optimize queries
5. Add a new shard (new daemon owning new loops) only with per-loop affinity

### When to Scale Down

**Indicators**:
- CPU utilization < 30% sustained
- Memory utilization < 40%
- Thread queue depth < 5
- Low concurrent thread count

**Actions**:
1. Reduce daemon resources or pool sizes
2. Consolidate PostgreSQL replicas
3. Drain and retire a shard only after its loops are idle

## Related Documentation

- [Production Setup](production-setup.md) - Single-node deployment
- [Monitoring Guide](monitoring.md) - Performance monitoring
- [Security Hardening](security.md) - Secure scaling
- [Backup Recovery](backup-recovery.md) - Database backup strategies

---

**Need scaling help?** See [Troubleshooting](../troubleshooting.md) or calculate capacity with formulas above.