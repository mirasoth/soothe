---
title: API Reference
layout: default
has_children: true
nav_order: 5
description: >-
  Core, daemon, and SDK package API knowledge articles.
permalink: /wiki/api-reference/
---

# API Knowledge Articles

These articles explain the *why* and *how* of each Soothe package — architectural decisions, integration points, workflows, and gotchas. For exhaustive field/method references, consult the source files linked in each article.

## Articles

| Article | Package | Role | Stability |
|---------|---------|------|-----------|
| [Core API](core-api.md) | `soothe` | CoreAgent & SootheRunner: configuration, protocols, agent construction, runner | ⚠️ Beta |
| [Daemon API](daemon-api.md) | `soothe_daemon` | SootheDaemon: background server, multi-transport, goal dispatch | ⚠️ Alpha |
| [SDK API](sdk-api.md) | `soothe_nano` (former `soothe_sdk`) | Plugin & contracts: decorators, events, wire, paths — dissolved 2026-10-13, migration table inside | ✅ Stable |
| [TS Client API](ts-client/) | `@mirasoth/soothe-client` | TypeScript WebSocket client: DaemonSession, CommandClient, ConnectionPool | ✅ Stable |

### Core (`soothe`) — Framework Foundation

The configuration model, protocol abstractions, agent construction pipeline, and execution runner. Defines the three-tier architecture (CoreAgent → SootheRunner → SootheDaemon) and the protocol system that makes every capability pluggable.

### Daemon (`soothe_daemon`) — Server Infrastructure

Long-running background server hosting `SootheRunner` instances. Manages WebSocket IPC, 15 messaging platform channels, client sessions, RPC commands, health checks, and daemon-owned rail-governed goal dispatch.

### SDK (`soothe_sdk`) — Client & Plugin API — DISSOLVED

The former `soothe-sdk` package was dissolved on 2026-10-13; its contracts moved to `soothe-nano` (plugin API, protocols, core events) and `soothe-client-python` (client contracts). See **[SDK API](sdk-api.md)** for the migration table. Transport clients live in the language SDKs — see **[Language Clients](../clients.md)**.

## Architectural Tiers

```
SootheDaemon    — IPC, transports, background scheduling
SootheRunner    — goal orchestration, strange-loop, protocols
CoreAgent       — pure execution: tools, subagents, middleware
```

Each tier has a strict contract: CoreAgent knows nothing about goals; SootheRunner knows nothing about the network; SootheDaemon coordinates everything. This enables embedding `CoreAgent` in any async process, using `SootheRunner` for agentic loops without a daemon, and running the full daemon for multi-client deployments.

## Import Paths

| Package | Primary Imports |
|---------|----------------|
| `soothe` | `from soothe.config import SootheConfig` · `from soothe.core.agent import CoreAgent, create_soothe_agent` · `from soothe.runner import SootheRunner` · `from soothe.protocols import MemoryProtocol, DurabilityProtocol` |
| `soothe_daemon` | `from soothe_daemon import SootheDaemon, run_daemon` · `from soothe_daemon.bootstrap import pid_path` |
| `soothe_nano` | `from soothe_nano.plugin import plugin, tool, subagent` · `from soothe_nano.core.events import SootheEvent` · `from soothe_nano.protocols import AsyncPersistStore, VectorStoreProtocol` · transport: `from soothe_client import WebSocketClient` |

## Version Compatibility

- **Python**: `>=3.11`
- **soothe**: `1.4.12`
- **soothe-nano**: `>=2.1.13`
- **LangChain**: Compatible with `langchain-core`, `langchain-community`

## Related Documentation

- [Architecture Overview](../architecture/index.md) — System architecture and design
- [Protocols Layer](../protocols/index.md) — Protocol specifications
- [Capabilities Layer](../capabilities/index.md) — Subagents, tools, MCP
- [Configuration Guide](../configuration-guide/index.md) — Configuration reference
- [RFC Specifications](../../../.platonic/specs/rfc-index.md) — Detailed RFCs for each component
