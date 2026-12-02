---
title: "Monitoring and Observability"
parent: Deployment
grand_parent: Wiki
nav_order: 2
description: Comprehensive guide for monitoring Soothe daemon, tracking LLM usage, and setting up observability.
---

# Monitoring and Observability Guide

Comprehensive guide for monitoring Soothe daemon, tracking LLM usage, and setting up observability.

## Overview

Soothe provides multiple observability layers:

1. **Langfuse Integration**: LLM traces, token usage, cost tracking
2. **Structured Logging**: Daemon logs, thread activity, errors
3. **Health Checks**: Kubernetes container health monitoring
4. **Thread Auditing**: Conversation history and goal execution logs
5. **Metrics**: Performance counters (via logging)

## Langfuse Integration (Recommended)

Langfuse provides LLM observability: traces, token counts, latency, cost tracking.

### Setup

**Self-hosted** (Helm dev stack):
```bash
make helm-dev-up
# UI: http://localhost:3300 (NodePort)
# Default: dev@soothe.local / SootheLangfuseLocalDev1
```
Langfuse is enabled only in `values-dev.yaml`; its database bootstrap SQL now
lives in the `langfuse.initSql` chart value.

**Cloud** (langfuse.com): Sign up → Create project → Get API keys.

### Configure Soothe

```yaml
observability:
  langfuse:
    enabled: true
    public_key: "${LANGFUSE_PUBLIC_KEY}"
    secret_key: "${LANGFUSE_SECRET_KEY}"
    host: "${LANGFUSE_HOST}"  # http://localhost:3300 (self-hosted) or https://cloud.langfuse.com
    environment: production
    sample_rate: 1.0  # Sample all traces (set lower for high-volume)
    trace_name: soothe_goal_execution
    tags:
      - soothe
      - production
    user_id: team-member-id  # Optional: User attribution
```

**Environment variables**:
```bash
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_HOST=http://localhost:3300  # Or https://cloud.langfuse.com
```

### Langfuse Features in Soothe

**Tracked automatically**:
- All LLM calls (CoreAgent, StrangeLoop, subagents)
- Token usage (prompt + completion)
- Latency per call
- Model selection (default/fast/think roles)
- Goal execution context
- Plan/Execute phase traces

**Trace structure**:
```
Goal Execution (trace)
  ├─ Plan Phase (span)
  │   ├─ LLM: Plan generation
  │   ├─ LLM: Plan assessment
  │   └─ Subagent: veritas
  │       └─ LLM: File search reasoning
  ├─ Execute Phase (span)
  │   ├─ LLM: Execute reasoning
  │   ├─ Tool: read_file (x3)
  │   ├─ LLM: Execute reasoning (iteration 2)
  │   └─ Tool: edit_file
  └─ Goal Completion (span)
      └─ LLM: Synthesis
```

### Langfuse Dashboard Usage

**View traces**:
1. Open Langfuse UI (http://localhost:3300)
2. Navigate to "Traces" section
3. Filter by:
   - Time range
   - User ID (if configured)
   - Model name
   - Tags (`soothe`, `production`)

**Key metrics**:
- **Total tokens**: Cost tracking
- **Average latency**: Performance monitoring
- **Model distribution**: Usage patterns
- **Error rate**: Failure detection

**Example queries**:
```sql
-- High-cost traces (Langfuse ClickHouse)
SELECT 
  trace_id,
  sum(total_tokens) as total_tokens,
  sum(latency_ms) as total_latency
FROM traces
WHERE timestamp > now() - INTERVAL 1 DAY
GROUP BY trace_id
ORDER BY total_tokens DESC
LIMIT 10;
```

### Cost Tracking

**Token cost estimation**:
```python
# Example: GPT-4o-mini pricing
prompt_cost = prompt_tokens * 0.15 / 1_000_000  # $0.15 per 1M tokens
completion_cost = completion_tokens * 0.60 / 1_000_000  # $0.60 per 1M tokens
total_cost = prompt_cost + completion_cost
```

**Langfuse dashboard**:
- "Usage" tab → Daily/Monthly token counts
- "Cost" tracking → Model-specific pricing

### Langfuse Best Practices

**Production recommendations**:
1. **Sampling**: Use `sample_rate` for high-volume deployments
   ```yaml
   observability:
     langfuse:
       sample_rate: 0.1  # Sample 10% of traces (cost reduction)
   ```

2. **User attribution**: Set `user_id` for team tracking
   ```yaml
   user_id: "${SOOTHE_USER_ID}"  # Environment variable per user
   ```

3. **Environment tagging**: Separate dev/prod traces
   ```yaml
   environment: "${ENVIRONMENT}"  # dev, staging, production
   ```

4. **Tags**: Add custom tags for filtering
   ```yaml
   tags:
     - soothe
     - team-alpha
     - project-x
   ```

## Structured Logging

Soothe emits structured JSON logs for daemon activity, thread execution, and errors.

### Log Locations

**Default paths**:
```bash
~/.soothe/logs/               # Daemon logs (SOOTHE_HOME)
~/.soothe/data/threads/       # Thread execution logs
/var/log/soothe/              # Production deployment (Helm/systemd)
```

### Configure Logging

```yaml
observability:
  log_file_path: /var/log/soothe/soothed.log
  log_file_level: INFO
  log_file_max_bytes: 5242880  # 5 MB
  log_file_backup_count: 3
  
  console:
    enabled: true
    level: WARNING
    stream: stderr
    format: '%(level_short)s %(name)s %(message)s'
  
  verbosity: normal  # quiet | normal | debug
  
  thread_logging_enabled: true
  thread_logging_retention_days: 30
  thread_logging_max_size_mb: 100
```

**Verbosity levels**:

| Level | Logs Included | Use Case |
|-------|---------------|----------|
| `quiet` | Errors only | Production (minimal overhead) |
| `normal` | Protocol events + errors | Standard monitoring |
| `debug` | Subagent events, tool calls, all events + heartbeat | Debugging |

### Log Structure

**Daemon log example**:
```json
{
  "timestamp": "2026-06-06T02:40:00Z",
  "level": "INFO",
  "logger": "soothe.daemon.server",
  "message": "Goal dispatched to worker",
  "goal_id": "goal-abc123",
  "thread_id": "thread-xyz789",
  "workspace": "/var/lib/soothe/workspaces/project1",
  "iteration": 3,
  "phase": "execute"
}
```

**Thread log example**:
```json
{
  "timestamp": "2026-06-06T02:40:15Z",
  "level": "DEBUG",
  "logger": "soothe.sloop.engine.strange_loop",
  "message": "Tool invocation completed",
  "tool_name": "read_file",
  "execution_time_ms": 150,
  "success": true,
  "thread_id": "thread-xyz789"
}
```

### Log Aggregation

**ELK Stack (Elasticsearch + Logstash + Kibana)**:

```yaml
# Filebeat configuration
filebeat.inputs:
  - type: log
    paths:
      - /var/log/soothe/*.log
    json.keys_under_root: true
    json.add_error_key: true

output.logstash:
  hosts: ["logstash:5044"]
```

**Loki (Grafana Stack)**:

```yaml
# Promtail configuration
scrape_configs:
  - job_name: soothe
    static_configs:
      - targets:
          - localhost
        labels:
          job: soothe
          __path__: /var/log/soothe/*.log
```

### Real-Time Log Monitoring

```bash
# Monitor daemon logs
tail -f ~/.soothe/logs/soothed.log

# Kubernetes logs (production daemon)
kubectl -n soothe-prod logs -f deploy/soothe-daemon

# systemd logs
sudo journalctl -u soothed -f

# Filter by level
tail -f ~/.soothe/logs/soothed.log | grep "ERROR"

# Filter by thread
tail -f ~/.soothe/logs/soothed.log | grep "thread-xyz789"
```

### Log Analysis Queries

**Find slow operations**:
```bash
grep "execution_time_ms" soothed.log | \
  awk -F'"execution_time_ms":' '{print $2}' | \
  awk -F',' '{print $1}' | \
  sort -n | tail -20
```

**Count errors by type**:
```bash
grep "ERROR" soothed.log | \
  awk -F'"message":"' '{print $2}' | \
  awk -F'"' '{print $1}' | \
  sort | uniq -c
```

**Thread execution summary**:
```bash
# Extract thread IDs
grep "thread_id" soothed.log | \
  awk -F'"thread_id":"' '{print $2}' | \
  awk -F'"' '{print $1}' | \
  sort -u
```

## Health Checks

### Kubernetes Health Checks

Defined as liveness/readiness probes on the `soothe-pgvector` StatefulSet and
`soothe-daemon` Deployment in the Helm chart:

```yaml
# Probe excerpt (as rendered by the chart)
livenessProbe:
  exec:
    command: ["pg_isready", "-U", "postgres"]   # soothe-pgvector
  initialDelaySeconds: 20
  periodSeconds: 5
  timeoutSeconds: 5
  failureThreshold: 12
readinessProbe:
  tcpSocket:
    port: 18765                                  # soothe-daemon
  initialDelaySeconds: 10
  periodSeconds: 30
  timeoutSeconds: 5
  failureThreshold: 3
```

**Monitor health status**:
```bash
make helm-prod-status
# or: kubectl -n soothe-prod get pods

# Expected output:
# NAME                              READY   STATUS
# soothe-pgvector-0                 1/1     Running
# soothe-daemon-...                 1/1     Running
```

### Daemon Health Checks

Health checks are performed via the `soothed doctor` command, which verifies daemon connectivity, database access, and overall system health:

```bash
soothed doctor
```

### systemd Health Monitoring

```bash
# Check service status
sudo systemctl status soothed

# Active: active (running)

# Check recent logs
sudo journalctl -u soothed -n 50
```

### PostgreSQL Health

```bash
# Check PostgreSQL connection
kubectl -n soothe-prod exec -it statefulset/soothe-pgvector -- pg_isready -U postgres

# Check database sizes
kubectl -n soothe-prod exec -it statefulset/soothe-pgvector -- psql -U postgres -c "
  SELECT datname, pg_size_pretty(pg_database_size(datname))
  FROM pg_database
  WHERE datname LIKE 'soothe_%';
"

# Check connection count
kubectl -n soothe-prod exec -it statefulset/soothe-pgvector -- psql -U postgres -c "
  SELECT count(*) FROM pg_stat_activity;
"
```

## Thread Auditing

Soothe maintains detailed logs for each thread/goal execution.

### Thread Audit Trace Location

```bash
# SQLite mode
~/.soothe/data/databases/audit.db

# PostgreSQL mode: the database registered under
# persistence.postgres_databases["audit"] (table audit_records)
```

### Thread Log Configuration

```yaml
observability:
  thread_logging_enabled: true
  thread_logging_retention_days: 30
  thread_logging_max_size_mb: 100
  
  global_history:
    enabled: true
    max_size: 5000
    dedup_window: 10
    retention_days: 90
```

### Thread Audit Trace Structure

**`audit_records` table** (per-thread append-only rows; `payload` is JSON):
```json
{
  "thread_id": "thread-xyz789",
  "seq": 42,
  "ts": "2026-06-06T02:40:05Z",
  "kind": "tool_call",
  "payload": {
    "kind": "tool_call",
    "tool_name": "read_file",
    "args": {"path": "src/main.py"},
    "args_truncated": false,
    "timestamp": "2026-06-06T02:40:05Z"
  }
}
```

Record kinds: `conversation` (user/assistant turns), `tool_call` (full args),
`tool_result` (content truncated to 2000 chars — full output lives in the
LangGraph checkpoints), `thinking` (model reasoning), `event`.

**`goal_log.json`**: Goal execution phases
```json
{
  "goal_id": "goal-abc123",
  "phases": [
    {
      "phase": "plan",
      "iterations": 1,
      "llm_calls": 2,
      "tools_invoked": ["veritas"],
      "duration_seconds": 5.2
    },
    {
      "phase": "execute",
      "iterations": 3,
      "llm_calls": 4,
      "tools_invoked": ["read_file", "grep", "edit_file"],
      "duration_seconds": 12.5
    }
  ]
}
```

### Thread Auditing Use Cases

**Performance analysis**:
```bash
# Extract execution time per goal
cat ~/.soothe/data/threads/*/goal_log.json | \
  jq '.phases[] | {phase, duration_seconds}'
```

**Tool usage patterns**:
```bash
# Count tool invocations
cat ~/.soothe/data/threads/*/goal_log.json | \
  jq '[.phases[].tools_invoked[]]' | \
  jq 'group_by(.) | map({tool: .[0], count: length})'
```

**Error investigation**:
```bash
# Find failed goals
sqlite3 ~/.soothe/data/databases/audit.db \
  "SELECT ts, thread_id, payload FROM audit_records WHERE payload LIKE '%error%' ORDER BY ts DESC LIMIT 50"
```

## Metrics and Performance Monitoring

### Key Metrics

**LLM Metrics** (via Langfuse):
- Total tokens per day/week/month
- Average latency per LLM call
- Model distribution (default/fast/think usage)
- Error rate (% failed LLM calls)

**Daemon Metrics** (via logs):
- Active threads
- Goal execution latency
- Tool invocation count
- Memory usage

**Database Metrics** (PostgreSQL):
- Connection pool size
- Query latency
- Database size growth
- Checkpoint write rate

### Performance Counters (via Logging)

Enable detailed metrics logging:

```yaml
observability:
  verbosity: debug
  log_file_level: INFO
```

**Metric log examples**:
```json
{
  "metric": "llm_call_latency",
  "value_ms": 1250,
  "model": "gpt-4o-mini",
  "role": "default",
  "tokens_prompt": 850,
  "tokens_completion": 420
}

{
  "metric": "tool_execution",
  "tool": "read_file",
  "execution_time_ms": 150,
  "success": true
}

{
  "metric": "goal_duration",
  "goal_id": "goal-abc123",
  "duration_seconds": 18.5,
  "iterations": 3,
  "llm_calls": 6
}
```

### Grafana Dashboard Setup

**Data sources**:
1. **Loki**: Log aggregation
2. **PostgreSQL**: Thread counts, database size
3. **Langfuse**: LLM metrics (via ClickHouse)

**Example Grafana queries**:

**LLM call latency** (Loki):
```logql
{% raw %}
{job="soothe"} | json | line_format "{{.value_ms}}" | metric_name="llm_call_latency"
{% endraw %}
```

**Active threads** (PostgreSQL):
```sql
SELECT count(*) FROM threads WHERE status = 'active';
```

**Database size** (PostgreSQL):
```sql
SELECT 
  datname,
  pg_size_pretty(pg_database_size(datname)) as size
FROM pg_database
WHERE datname LIKE 'soothe_%';
```

## Job Lifecycle Notify Tuning

Soothe pushes job-root lifecycle alerts (completed, failed, suspended
timeout) to email, webhook, and Feishu sinks via the `NotificationRouter`.
Three thresholds control alert behavior and are fully configurable.

### Tunable Thresholds

| Threshold | Config Key | Default | Range | Effect |
|-----------|-----------|---------|-------|--------|
| Suspend escalation multiplier | `agent.autopilot.notify.suspend_escalation_multiplier` | `2.0` | 1.0–10.0 | Multiplies `suspend_after_seconds` (default 2700s) to set the WARNING→ERROR escalation point. At 2.0, a job suspended ≥5400s escalates to ERROR severity. Lower for faster escalation (1.5 = 4050s), higher for more tolerance (3.0 = 8100s). |
| Dedup TTL | `agent.autopilot.notify.dedup_ttl_seconds` | `86400` (24h) | 0+ | Dedup keys (`{job_id}:{kind}:{generation}`) expire after TTL, allowing long-running jobs to re-notify when state changes past the window. Set `0` to disable expiry (keys persist indefinitely — original behavior). |
| Email rate limit | `agent.autopilot.notify.sinks.email.rate_limit_seconds` | `5.0` | 0.0–300.0 | Minimum seconds between email sends to the same recipient (per job+kind+address key). Set `0` to disable rate-limiting. |

### Severity Classification

The router classifies each alert using structural signals only (no keyword
heuristics per RFC-630):

| Kind | Baseline | Escalation Signal | Escalated Severity |
|------|----------|-------------------|-------------------|
| `job.completed` | INFO | Failed/active child goals, maturity blockers | WARNING |
| `job.suspended_timeout` | WARNING | Suspended ≥ multiplier × threshold | ERROR |
| `job.failed` | ERROR | — (always ERROR) | — |

### Production Tuning Guide

**Tighten escalation (noisier alerts)**:
```yaml
agent:
  autopilot:
    notify:
      suspend_escalation_multiplier: 1.5  # Escalate at 4050s instead of 5400s
      dedup_ttl_seconds: 3600             # Re-notify after 1h instead of 24h
```

**Loosen escalation (fewer alerts)**:
```yaml
agent:
  autopilot:
    notify:
      suspend_escalation_multiplier: 3.0  # Tolerate up to 8100s before escalation
      dedup_ttl_seconds: 172800          # 48h dedup window
```

**High-volume SMTP provider (rate limit)**:
```yaml
agent:
  autopilot:
    notify:
      sinks:
        email:
          rate_limit_seconds: 30.0  # Max one email per 30s per recipient
```

**Disable rate-limiting entirely**:
```yaml
agent:
  autopilot:
    notify:
      sinks:
        email:
          rate_limit_seconds: 0.0
```

### Deployment Steps

1. **Edit config**: Override thresholds in `config/develop/soothe.yml` (dev) or your production config file. All three keys live under `agent.autopilot.notify`.

2. **Restart daemon**:
   ```bash
   # Helm / Kubernetes
   kubectl -n soothe-prod rollout restart deploy/soothe-daemon

   # systemd
   sudo systemctl restart soothed
   ```

3. **Verify config loaded**: Check daemon startup logs for notify config:
   ```bash
   grep "notify" ~/.soothe/logs/soothed.log | tail -5
   ```

4. **Test alert delivery**: Submit a test job and verify email/webhook receipt:
   ```bash
   soothe autopilot submit "test alert routing"
   # Watch logs for NotifyIntent dispatch
   tail -f ~/.soothe/logs/soothed.log | grep -i notify
   ```

5. **Monitor for 24h**: Verify dedup TTL allows re-notification after the configured window. Check that escalation severity matches expected behavior for long-suspended jobs.

### Rollback

All defaults preserve prior behavior. To revert to pre-tuning defaults:
- Set `suspend_escalation_multiplier: 2.0` (or remove the key entirely)
- Set `dedup_ttl_seconds: 86400` (or remove)
- Set `rate_limit_seconds: 5.0` (or remove)

Removing the keys from your config causes the Pydantic model defaults to apply, which match the original hardcoded values.

### Alerting Rules

**Critical alerts**:

1. **LLM error rate > 5%**:
   ```yaml
   alert: llm_error_rate_high
   expr: rate(llm_errors[5m]) / rate(llm_calls[5m]) > 0.05
   severity: critical
   ```

2. **PostgreSQL connection exhaustion**:
   ```yaml
   alert: postgres_connections_exhausted
   expr: postgres_connections > 180
   severity: critical
   ```

3. **Daemon memory > 3GB**:
   ```yaml
   alert: daemon_memory_high
   expr: daemon_memory_mb > 3000
   severity: warning
   ```

4. **Goal execution timeout**:
   ```yaml
   alert: goal_execution_timeout
   expr: goal_duration_seconds > 300
   severity: warning
   ```

## Monitoring Checklist

### Production Monitoring Setup

- [ ] Langfuse enabled with API keys
- [ ] Log aggregation configured (ELK/Loki)
- [ ] Health checks verified (Helm/systemd)
- [ ] Grafana dashboards created
- [ ] Alerting rules configured
- [ ] Thread auditing enabled
- [ ] Log retention policy set
- [ ] Notify thresholds tuned for job-duration profile
- [ ] Email/webhook sink delivery verified with test job

### Daily Monitoring Tasks

```bash
# Check daemon health
kubectl -n soothe-prod get pods

# Check PostgreSQL health
kubectl -n soothe-prod exec -it statefulset/soothe-pgvector -- pg_isready

# Review recent errors
grep "ERROR" ~/.soothe/logs/soothed.log | tail -20

# Check Langfuse traces
# Open http://localhost:3300 → Traces → Last 24 hours

# Review thread activity
psql -h postgres-host -U user -d soothe_metadata \
  -c "SELECT count(*), status FROM threads GROUP BY status"
```

### Weekly Monitoring Tasks

```bash
# Token usage summary (Langfuse dashboard)
# Navigate to "Usage" tab

# Database size growth
psql -c "SELECT datname, pg_size_pretty(pg_database_size(datname)) FROM pg_database WHERE datname LIKE 'soothe_%'"

# Log retention cleanup
find ~/.soothe/logs -name "*.log" -mtime +30 -delete

# Thread log cleanup
find ~/.soothe/runs -type d -mtime +30 -exec rm -rf {} +
```

## Troubleshooting Monitoring Issues

### Langfuse Connection Failed

**Error**: `Langfuse connection error` or `Failed to send trace`

**Solution**:
1. Check Langfuse service running: `kubectl -n soothe-dev get deploy/soothe-langfuse-web`
2. Verify API keys: `kubectl -n soothe-prod exec deploy/soothe-daemon -- env | grep LANGFUSE`
3. Test Langfuse API:
   ```bash
   curl -H "Authorization: Bearer ${LANGFUSE_SECRET_KEY}" \
     ${LANGFUSE_HOST}/api/public/v1/traces
   ```

### Log File Permissions

**Error**: `Permission denied: /var/log/soothe/soothed.log`

**Solution**:
```bash
# Fix permissions
sudo chown -R soothe:soothe /var/log/soothe
sudo chmod 755 /var/log/soothe
sudo chmod 644 /var/log/soothe/soothed.log
```

### PostgreSQL Monitoring Connection

**Error**: `psql: connection refused`

**Solution**:
```bash
# Check PostgreSQL running
kubectl -n soothe-prod exec -it statefulset/soothe-pgvector -- pg_isready

# Check network connectivity (DNS resolution of the pgvector Service)
kubectl -n soothe-prod exec deploy/soothe-daemon -- getent hosts soothe-pgvector

# Verify credentials
kubectl -n soothe-prod exec -it statefulset/soothe-pgvector -- psql -U postgres -d soothe_metadata -c "SELECT 1"
```

## Advanced Observability Patterns

### Pattern 1: Full Stack Observability

```
┌─────────────┐
│  Langfuse   │  ← LLM traces, tokens, cost
└─────────────┘
       ↓
┌─────────────┐
│  Grafana    │  ← Dashboards, alerting
└─────────────┘
       ↓
┌─────────────────┬──────────────┐
│ Loki            │ PostgreSQL   │
│ (Logs)          │ (Metrics)    │
└─────────────────┴──────────────┘
```

### Pattern 2: Minimal Production Monitoring

```
┌─────────────┐
│  Langfuse   │  ← LLM traces (sample_rate: 0.1)
│  (Cloud)    │
└─────────────┘
       ↓
┌─────────────┐
│  File logs  │  ← INFO level, 30-day retention
│  + grep     │
└─────────────┘
```

### Pattern 3: Debugging Setup

```
┌─────────────┐
│  Langfuse   │  ← Full traces (sample_rate: 1.0)
│  (Local)    │
└─────────────┘
       ↓
┌─────────────┐
│  Debug logs │  ← verbosity: debug
└─────────────┘
       ↓
┌─────────────┐
│ Thread logs │  ← Full conversation audit
└─────────────┘
```

## Next Steps

After setting up monitoring:

1. **Security**: Configure secure monitoring → [Security Hardening](security.md)
2. **Scaling**: Plan for monitoring growth → [Scaling Strategies](scaling.md)
3. **Backup**: Protect monitoring data → [Backup Recovery](backup-recovery.md)

## Related Documentation

- [Deployment Guide](index.md) - Production deployment overview
- [Production Setup](production-setup.md) - Deployment steps
- [Configuration Guide](../configuration-guide/index.md) - Observability settings
- [Debugging Guide](../howto_debug.md) - Detailed debugging with logs
- [Langfuse Documentation](https://langfuse.com/docs)

---

**Need help?** See [Troubleshooting](../troubleshooting.md) or check Langfuse logs.