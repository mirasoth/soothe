---
title: Troubleshooting & Debugging
parent: Wiki
has_children: true
nav_order: 10
description: >-
  Diagnostic guides and solutions.
permalink: /wiki/troubleshooting/
canonical: troubleshooting/index.md
---

# Troubleshooting & Debugging

Diagnostic guides and solutions for common issues, errors, and debugging techniques in Soothe.

> **Canonical hub.** The root `troubleshooting.md` is a redirect to this page.
> For deep debugging, see the [Debug Guide](../howto_debug.md) — log file locations, verbose output, and diagnostic strategies.

---

## API Key Issues

### Error: Could not resolve model

**Error**: `Could not resolve model openai:gpt-4o-mini`

**Solution**: Set your OpenAI API key:

```bash
export OPENAI_API_KEY=sk-your-key-here
```

Or in `.env` file:

```bash
OPENAI_API_KEY=sk-your-key-here
```

### Error: Invalid API key

**Error**: `Invalid API key provided`

**Solution**:
1. Verify the key is correct
2. Check for typos or extra spaces
3. Ensure the key has necessary permissions
4. Try regenerating the key from the provider dashboard

## Subagent Issues

### Optional soothe-plugins delegate not working

Optional delegated agents ship in **`soothe-plugins`**, not as `soothe[…]` extras. Install that package and follow its README for provider keys, extras, and `subagents.*` YAML.

Ensure matching `subagents.<name>.enabled: true` in your agent config for the delegate you enabled.

### Subagent Disabled

**Error**: `Subagent '<name>' is disabled`

**Solution**: Enable in configuration:

```yaml
subagents:
  <name>:
    enabled: true
```

## WebSocket Connection Issues

### Error: WebSocket connection failed

**Error**: `WebSocket connection failed` or `Connection refused`

**Solution**:

1. Check daemon status:
```bash
soothed status
```

2. Ensure WebSocket is enabled in `~/.soothe/config/daemon.yml`:
```yaml
transports:
  websocket:
    enabled: true
    host: "127.0.0.1"
    port: 8765
```

3. Restart daemon:
```bash
soothed stop
soothed start
```

### Error: Connection timeout

**Error**: `WebSocket connection timeout`

**Solution**:
1. Check firewall settings
2. Verify host and port are correct
3. Ensure no other process is using the port

## Authentication Errors

### Error: Authentication failed

**Error**: `401 Unauthorized` or `Authentication required`

**Solution**:

Soothe does not include built-in authentication. If you're seeing auth errors, they're coming from your reverse proxy.

1. **Check reverse proxy configuration**: Ensure API key/JWT validation is configured correctly
2. **Verify credentials**: Check that you're sending the correct auth header
3. **Check reverse proxy logs**: Auth errors are logged by nginx/Caddy/Traefik, not Soothe

**Example with nginx**:
```nginx
# Check nginx error logs
tail -f /var/log/nginx/error.log

# Verify API key in request
curl -H "X-API-Key: your-api-key" \
  https://soothe.example.com/ws
```

**Example with Caddy**:
```bash
# Check Caddy logs
journalctl -u caddy -f

# Verify JWT token
curl -H "Authorization: Bearer your-jwt-token" \
  https://soothe.example.com/ws
```

### Error: CORS policy blocked

**Error**: `CORS policy blocked` in the client developer tools

**Solution**: CORS is handled at two layers:

1. **Soothe-side** — add your origin to allowed CORS origins in `~/.soothe/config/daemon.yml`, then restart the daemon:

```yaml
transports:
  websocket:
    enabled: true
    cors_origins:
      - "http://localhost:*"
      - "http://127.0.0.1:*"
      - "http://myapp.example.com"  # Your origin
```

```bash
soothed stop
soothed start
```

2. **Reverse-proxy-side** (when Soothe sits behind nginx/Caddy) — set the CORS headers there:

```nginx
location / {
    add_header Access-Control-Allow-Origin "https://your-app.example.com";
    add_header Access-Control-Allow-Methods "GET, POST, OPTIONS";
    add_header Access-Control-Allow-Headers "X-API-Key, Content-Type";

    if ($request_method = OPTIONS) {
        return 204;
    }

    proxy_pass http://localhost:8765;
}
```

See [Multi-Transport Setup](../multi-transport.md#cors-configuration) for details.

## Daemon Issues

### Error: Address already in use

**Error**: `Address already in use: 127.0.0.1:8765`

**Solution**: Port 8765 is in use by a previous daemon instance

```bash
soothed stop
soothed start
```

### Error: Daemon won't start

**Error**: Daemon exits immediately

**Solution**:

1. Check logs:
```bash
tail -f ~/.soothe/logs/soothed.log
```

2. Enable debug mode:
```bash
export SOOTHE_DEBUG=true
soothed start
```

3. Verify configuration file syntax:
```bash
python -c "import yaml; yaml.safe_load(open('~/.soothe/config/nano.yml'.replace('~', '$HOME')))"
```

### Error: Daemon not responding

**Error**: Commands hang or timeout

**Solution**:

1. Check daemon status:
```bash
soothed status
```

2. Restart daemon:
```bash
soothed stop
soothed start
```

3. Check for zombie processes:
```bash
ps aux | grep soothe
kill -9 <pid>  # If needed
```

### Error: `Request exceeded … timeout` / step cancelled after ~14 days

**Symptoms**: Daemon log shows `request timeout (1209600s)` or `RuntimeError: Request exceeded 1209600s timeout`; step marked `cancelled`; goal did not complete.

**Cause**: The turn exceeded `thread_pool.request_timeout_seconds` (default **14 days**).

**Solution**:

1. Continue the loop if checkpoint state is good: `soothe loop continue <loop_id>`
2. Raise or disable the cap in `~/.soothe/config/daemon.yml`:
   ```yaml
   thread_pool:
     request_timeout_seconds: 0  # no timeout
   ```
3. Restart daemon after config changes: `soothed stop && soothed start`

See [Production Setup — Request timeouts](../deployment/production-setup.md#request-timeouts).

## Thread Issues

### Error: Thread not found

**Error**: `Thread abc123 not found`

**Solution**:

1. List available threads:
```bash
soothe loop list
```

2. Check thread ID spelling
3. Verify thread hasn't been deleted

### Error: Thread corrupted

**Error**: `Failed to load thread`

**Solution**:

1. Export thread data if possible:
```bash
soothe loop show abc123
```

2. Delete and recreate:
```bash
soothe loop delete abc123
```

## Vector Store Issues

### Error: Connection refused (PostgreSQL)

**Error**: `Connection refused` for pgvector

**Solution**:

1. Start infrastructure (development stack):
```bash
make helm-dev-up  # pgvector + Langfuse
```

2. Configure connection:
```yaml
vector_store_provider: pgvector
vector_store_config:
  dsn: "postgresql://postgres:postgres@localhost:5432/vectordb"
```

### Error: Collection not found

**Error**: `Collection 'soothe_skillify' not found`

**Solution**: Collections are created automatically on first use. Ensure the vector store is running and accessible.

## Model Resolution Issues

### Error: Provider not found

**Error**: `Provider 'openai' not found`

**Solution**: Ensure provider name matches:

```yaml
providers:
  - name: openai  # Must match router reference
    provider_type: openai
    api_key: "${OPENAI_API_KEY}"

router_profiles:
  - name: default
    router:
      default: "openai:gpt-4o-mini"  # "openai" matches provider name
```

### Error: Model not found

**Error**: `Model 'gpt-4o-mini' not available`

**Solution**: Add model to provider list:

```yaml
providers:
  - name: openai
    models:
      - gpt-4o-mini  # Add here
      - gpt-4o
```

## Performance Issues

### Slow Response Times

**Solution**:

1. Check network latency
2. Route simple tasks to a smaller model via a `fast` role in your active `router_profiles` entry:
```yaml
router_profiles:
  - name: default
    router:
      fast: "openai:gpt-4o-mini"
```

3. Stabilize the cacheable prefix (RFC-214): keep workspace blocks and tool schemas
   stable across hops; enable `progressive_tools` and cap `workspace_instructions_max_chars`
   in `nano.yml`. Provider-specific cache APIs are not configured via a single YAML flag.

### High Memory Usage

**Solution**:

1. Reduce context size:
```yaml
context:
  max_tokens: 8000
```

2. Archive old threads:
```bash
soothe loop prune abc123 --dry-run
```

3. Restart daemon periodically

## Debug Mode

Enable verbose logging with `SOOTHE_DEBUG=true` (CLI or `soothed start`) or `debug: true` in YAML. The [Debug Guide](../howto_debug.md) covers log locations (`~/.soothe/logs/`, `~/.soothe/runs/`), real-time log monitoring, LLM tracing, TUI verbosity levels, and performance profiling.

## Getting Help

1. Use `/help` in the TUI to see available commands
2. Check logs: `~/.soothe/logs/soothed.log`, `~/.soothe/logs/soothe.log`, `~/.soothe/logs/soothe-cli.log`
3. Review configuration: `~/.soothe/config/nano.yml`
4. Check the [documentation](../) and the [Debug Guide](../howto_debug.md)
5. Review RFCs and implementation guides in `.platonic/specs/` and `.platonic/impl/`

## Related Guides

- [Debug Guide](../howto_debug.md) - Enable debug logs, diagnose issues, log locations
- [Configuration Guide](../configuration-guide/index.md) - Configuration reference
- [Daemon Management](../daemon-management.md) - Daemon lifecycle
- [Multi-Transport Setup](../multi-transport.md) - Transport configuration
- [Authentication](../authentication.md) - Auth setup
