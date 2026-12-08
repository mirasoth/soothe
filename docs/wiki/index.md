---
title: Wiki
layout: default
nav_order: 2
has_children: true
description: >-
  Soothe documentation wiki — comprehensive guides for users, developers, and operators.
permalink: /wiki/
---

# Soothe Wiki

> **Goal-driven orchestration framework for building 24/7 long-running autonomous agents**

Welcome to the Soothe documentation. This wiki provides comprehensive guides for users, developers, and operators.

---

## 🚀 Quick Start

**New to Soothe?** Start with **[Quick Start](getting-started/Quick-Start.md)** — install CLI, start the daemon (Helm or local), run your first prompt. Then browse [Getting Started](getting-started/index.md) for installation details and core concepts.

---

## 📖 Documentation Index

### 🚀 Getting Started

- **[Getting Started Hub](getting-started/index.md)** - Start here!
  - **[Installation](getting-started/Installation.md)** - System requirements, installation methods, troubleshooting
  - **[Quick Start](getting-started/Quick-Start.md)** - Install, daemon, first prompt, production
  - **[Basic Concepts](getting-started/Basic-Concepts.md)** - Core architecture and concepts
- **[Language Clients](clients.md)** - Python / TypeScript / Go / Rust WebSocket SDKs
- **[CLI Reference](cli-reference.md)** - Complete CLI documentation with examples
- **[TUI Guide](tui-guide.md)** - Terminal UI, slash commands, keyboard shortcuts
- **[Architecture Overview](architecture/index.md)** ⭐ - System design and concepts

### 🤖 Core Capabilities

- **[Autonomous Mode](autonomous-mode.md)** - Multi-step autonomous task execution
- **[Subagents](subagents.md)** - Specialized subagents (planner, deep_research, veritas, etc.)
- **[Thread Management](thread-management.md)** - Conversation threads and session resumption

### 🔧 Configuration & Management

- **[Configuration Guide](configuration-guide/index.md)** ⭐ - Complete configuration reference
  - **[YAML Reference](configuration-guide/yaml-reference.md)** - Full YAML schema with all options
  - **[Environment Variables](configuration-guide/environment-variables.md)** - SOOTHE_* variables reference
  - **[Common Patterns](configuration-guide/common-patterns.md)** - Real-world configuration examples
  - **[Provider Setup](configuration-guide/provider-setup.md)** - LLM providers, vector stores, persistence
- **[Configuration (Quick Reference)](configuration.md)** - Quick config overview
- **[Daemon Management](daemon-management.md)** - Daemon lifecycle (start, stop, attach)
- **[Transport Setup](multi-transport.md)** - WebSocket transport configuration
- **[Authentication](authentication.md)** - External authentication with reverse proxies

### 🚀 Deployment & Operations

- **[Deployment Guide](deployment/index.md)** ⭐ - Production deployment patterns
  - **[Production Setup](deployment/production-setup.md)** - Helm, systemd, Kubernetes
  - **[Monitoring & Observability](deployment/monitoring.md)** - Langfuse, logs, health checks
  - **[Security Hardening](deployment/security.md)** - Reverse proxy, TLS, access control
  - **[Scaling Strategies](deployment/scaling.md)** - Horizontal scaling, Kubernetes, performance tuning
  - **[Backup & Recovery](deployment/backup-recovery.md)** - PostgreSQL backup, disaster recovery

### 🏗️ Architecture & Core Modules

- **[Core Modules Overview](core/index.md)** ⭐ - Core framework architecture
  - **[Agent Factory](core/agent-factory.md)** - CoreAgent construction and runtime
  - **[SootheRunner](core/runner.md)** - Protocol-orchestrated execution
  - **[StrangeLoop](core/strangeloop.md)** - Plan-Execute loop for single goals
  - **[ContextEngine](core/context-engine.md)** - Autonomous goal management
  - **[Event System](core/events.md)** - Event infrastructure and registration
  - **[Protocol Resolver](core/resolver.md)** - Protocol wiring from config
  - **[Workspace Management](core/workspace.md)** - Workspace resolution and validation
- **[Architecture Overview](architecture/index.md)** - System design and concepts

### 🔧 Backend Implementations

- **[Backends Overview](backends/index.md)** ⭐ - Protocol implementations
  - **[Memory Backends](backends/memory-backends.md)** - MemU semantic memory
  - **[Durability Backends](backends/durability-backends.md)** - SQLite, PostgreSQL thread storage
  - **[Persistence Backends](backends/persistence-backends.md)** - Key-value storage
  - **[Vector Store Backends](backends/vector-store-backends.md)** - PGVector, SQLiteVec, Weaviate
  - **[Policy Backends](backends/policy-backends.md)** - Config-driven security policies

### 🛠️ Troubleshooting

- **[Troubleshooting](troubleshooting.md)** - Common issues, error messages, and solutions
- **[Debug Guide](howto_debug.md)** - Log locations, verbose output, diagnostic strategies
- **[Query Processing Flow](query-processing-flow.md)** - How queries flow through the system

### 📚 Reference & Community

Top-level docs (also in the site sidebar):

- **[FAQ](faq.md)** ⭐ - Frequently asked questions organized by topic
- **[CHANGELOG](changelog.md)** - Release notes (synced from root `CHANGELOG.md`)
- **[API Reference](api-reference/index.md)** - Core, daemon, and SDK package APIs

Also in this wiki:

- **[Testing Guide](testing-guide.md)** - Comprehensive testing workflow
- **[Contributing Guide](contributing-guide.md)** - Development workflow and code standards

---

## 🏗️ Architecture at a Glance

Soothe runs a three-level execution model — **ContextEngine** (multi-goal DAGs) delegates single goals to **StrangeLoop** (Plan → Execute, max ~8 iterations), which delegates steps to **CoreAgent** (Model → Tools → Model, LangGraph native). See [Architecture Overview](architecture/index.md) for the full model, framework stack, and design principles.

---

## 📚 Additional Resources

- **[User Guides](user-guides/index.md)** - Comprehensive usage guide with detailed examples
- **[RFCs & Specifications](../../.platonic/specs/)** - Technical architecture and design documents
- **[Implementation Guides](../../.platonic/impl/)** - Development documentation
- **[PyPI Package](https://pypi.org/project/soothe/)** - Install the latest version
- **[GitHub Repository](https://github.com/mirasoth/soothe)** - Source code and issues
- **[DeepWiki](https://deepwiki.com/mirasoth/soothe)** - AI-powered documentation search

---

## Feature Status

| Feature | Status | Documentation |
|---------|--------|---------------|
| **Intelligent Execution Loop** | ✅ Production Ready | [RFC-201](../../.platonic/specs/loop/RFC-LOOP-001-strangeloop-plan-execute-loop.md) |
| **Deep Research Subagent** | ✅ Production Ready | [Subagents Guide](subagents.md#deep-research-deep_research) |
| **Plugin System** | ✅ Production Ready | [RFC-600](../../.platonic/specs/plugin/RFC-PLUG-001-plugin-extension-system.md) |
| **Multi-Transport Daemon** | ✅ Production Ready | [Multi-Transport Setup](multi-transport.md) |
| **Thread Management** | ✅ Production Ready | [Thread Management](thread-management.md) |
| **Security Policies** | ✅ Production Ready | [RFC-102](../../.platonic/specs/coreagent/RFC-CORE-003-security-filesystem-policy.md) |
| **Autonomous Mode** | 🚧 Experimental | [Autonomous Mode](autonomous-mode.md) |

---

## 🆘 Getting Help

- **Documentation**: You're here! Browse the guides above.
- **Troubleshooting**: See the [Troubleshooting Guide](troubleshooting.md)
- **Issues**: Report bugs on [GitHub Issues](https://github.com/mirasoth/soothe/issues)
- **Community**: Join discussions on GitHub Discussions

---

## Contributing

Interested in contributing to Soothe? See:

- **[AGENTS.md](../../AGENTS.md)** - Development guide for AI agents
- **[Contributing Guide](contributing-guide.md)** - Development workflow and code standards