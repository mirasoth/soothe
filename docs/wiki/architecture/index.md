---
title: Architecture
parent: Wiki
has_children: true
nav_order: 3
description: >-
  System design, three-level execution model, and design principles.
permalink: /wiki/architecture/
---

# Architecture Overview

**Soothe** is a goal-driven orchestration framework for 24/7 autonomous agents. It extends [deepagents](https://github.com/mirasoth/deepagents) with planning, context engineering, security policy, durability, and remote agent interop.

Soothe does not implement domain logic. It composes capabilities from others — langchain tools, MCP servers, deepagents subagents, ACP/A2A remote agents — and adds orchestration: wiring, delegation, lifecycle management, and context continuity.

---

## Three-Level Execution

Soothe operates through a hierarchical execution model with three tiers. Each tier delegates downward:

| Tier | Scope | Loop Pattern | Delegates To | RFC |
|------|-------|--------------|--------------|-----|
| **ContextEngine** | Long-running multi-goal DAGs | Goal → PLAN → PERFORM → REFLECT → Update | StrangeLoop | RFC-624/625 |
| **StrangeLoop** | Single-goal iterative refinement | Plan → Execute (max ~8 iterations) | CoreAgent | RFC-201 |
| **CoreAgent** | Model → Tools → Model turn loop | LangGraph native execution | langgraph | RFC-100 |

ContextEngine manages the goal DAG (priorities, dependencies, decomposition). StrangeLoop executes a single goal through iterative Plan-Execute cycles. CoreAgent is the pure execution runtime — no goal awareness, just prompts and tools.

---

## Framework Stack

```
+------------------------------------------------------+
|  Soothe (orchestration framework)                    |
|  - ContextEngine: Autonomous Goal Management         |
|  - StrangeLoop: Agentic Goal Execution               |
|  - CoreAgent: Runtime                                |
|  - MemoryProtocol, PlannerProtocol,                  |
|    PolicyProtocol, DurabilityProtocol                |
+------------------------------------------------------+
|  deepagents (agent framework)                        |
|  - BackendProtocol, AgentMiddleware,                 |
|    SubAgent/CompiledSubAgent, SummarizationMiddleware|
+------------------------------------------------------+
|  langchain / langgraph (runtime)                     |
|  - BaseChatModel, BaseTool, StateGraph,              |
|    Checkpointer, BaseStore, RemoteGraph              |
+------------------------------------------------------+
```

### Stack Responsibilities

| Tier | Components | Responsibility |
|------|------------|----------------|
| **Soothe** | ContextEngine, StrangeLoop, CoreAgent, Protocols | Orchestration, planning, durability, policy |
| **deepagents** | SubAgent, Middleware, Backend | Agent construction, summarization, backends |
| **langchain/langgraph** | Models, Tools, StateGraph | Runtime execution, state management |

---

## Module Map

Soothe is a monorepo of three owned packages with a one-way dependency DAG: `soothe` (host) → `soothe-daemon` → `soothe-cli`. Shared contracts live in the PyPI `soothe-nano` package (plugin API, protocols, core events); language clients are consumed as submodules under `client/`. Community plugins ship from the external `mirasoth/soothe-plugins` repository.

| Package | Purpose | Key Modules |
|---------|---------|-------------|
| **soothe** | Core runtime & host | `coreagent/` (CoreAgent factory, builder), `sloop/` (StrangeLoop: engine, stations, orchestrator), `context/` (ContextEngine: engine, projection, ledger, DAG, stores), `runner/` (SootheRunner, resolver, thread manager), `protocols/` (runner), `rails/` (LoopRail), `subagents/` (veritas), `identity/`, `workspace/`, `events/`, `persistence/`, `security/`, `prompts/`, `config/` |
| **soothe-daemon** | Process lifecycle & server | `server/` (WS), `channels/`, `cron/`, `runtime/`, `bootstrap/`, `health/`, `query/`, `events/`, `display/`, `notify/`, `protocol/`, `persistence/`, `admin_rpc.py` |
| **soothe-cli** | CLI / TUI | `cli/` (Typer commands), `tui/` (Textual UI), `runtime/`, `config/` |

> The former `soothe-sdk` package was dissolved (2026-10-13): contracts moved to `soothe-nano` (PyPI), host copies in `soothe.wire` / `soothe.display` / `soothe.ux`, and client contracts to `soothe-client-python`. The former `soothe-autopilot` package was removed (2026-09-10): autopilot runs loop-native through rails (`agent.rail`).

---

## Protocol Architecture

Soothe follows a **protocol-first, runtime-second** design. Every module is defined as a protocol (abstract interface) inheriting from a common `Protocol` ABC. Default implementations use langchain/langgraph, but protocols carry no runtime dependency.

| Protocol | Purpose | RFC |
|----------|---------|-----|
| **MemoryProtocol** | Memory management (keyword, vector) | [RFC-PROT-003](../../../.platonic/specs/protocol/RFC-PROT-003-memory-protocol-architecture.md) |
| **PlannerProtocol** | Planning and goal decomposition | [RFC-PROT-004](../../../.platonic/specs/protocol/RFC-PROT-004-planner-protocol-architecture.md) |
| **PolicyProtocol** | Security policy enforcement | [RFC-PROT-005](../../../.platonic/specs/protocol/RFC-PROT-005-policy-protocol-architecture.md) |
| **DurabilityProtocol** | State persistence and recovery | [RFC-PROT-006](../../../.platonic/specs/protocol/RFC-PROT-006-durability-protocol-architecture.md) |
| **VectorStoreProtocol** | Vector database abstraction | [RFC-PROT-001](../../../.platonic/specs/protocol/RFC-PROT-001-protocol-registry.md) |
| **LoopWorkingMemoryProtocol** | Working memory for StrangeLoop | `soothe.protocols.loop_working_memory` |
| **CoreAgentProtocol** | CoreAgent runtime contract | [RFC-CORE-001](../../../.platonic/specs/coreagent/RFC-CORE-001-coreagent-runtime.md) |
| **OperationSecurityProtocol** | Operation-level security | [RFC-CORE-008](../../../.platonic/specs/coreagent/RFC-CORE-008-operation-security-protocol.md) |

> **Note**: `ContextProtocol` (RFC-302 draft) was never implemented. Context management is handled by `ContextEngine` (`soothe.context`) directly, not via a protocol abstraction.

---

## Data Flow

**Query processing**: User → CLI/Daemon → Thread Manager → StrangeLoop (Plan → Execute loop) → CoreAgent (Model → Tools → Model) → Tool Execution → Response Stream → User.

**Event flow**: Tool Execution → `soothe.*` Event → Middleware Processing → Event Emitter → Daemon → WebSocket → CLI/TUI.

---

## Design Principles

1. **Protocol-First, Runtime-Second** — Every module is a protocol (abstract interface). Default implementations use langchain/langgraph, but protocols carry no runtime dependency.
2. **Extend deepagents, Don't Fork It** — Soothe adds protocols deepagents lacks (context, memory, planning, security, durability, remote agents). Everything deepagents provides is used as-is.
3. **Orchestration is the Product** — Soothe composes capabilities from others (wiring, delegation, lifecycle management, context continuity). No domain logic.
4. **Unbounded Context, Bounded Projection** — The orchestrator accumulates knowledge without limit; projection injects a token-budget-aware subset into prompts.
5. **Durable by Default** — Agent state is persistable and resumable. Crashes recover from the last checkpoint.
6. **Plan-Driven Execution** — Complex goals decompose into steps via two-phase planning (status assessment → plan generation). Simple queries bypass planning.
7. **Least-Privilege Delegation** — Every tool/subagent call passes through PolicyProtocol. Subagents inherit narrower permissions than their parent.
8. **Controlled Concurrency** — Plan steps declare dependencies (DAG); independent steps run in parallel within configurable limits.
9. **Uniform Delegation Envelope** — Local subagents, MCP tools, ACP endpoints, A2A peers, and LangGraph remote graphs all use the same `SubAgent`/`CompiledSubAgent` interface.

---

## Related RFCs

Key specs by area (see the [full RFC index](../../../.platonic/specs/rfc-index.md) for the complete catalog):

| Area | RFCs |
|------|------|
| Conceptual | [RFC-000](../../../.platonic/specs/RFC-000-system-conceptual-design.md), [RFC-001](../../../.platonic/specs/RFC-001-core-modules-architecture.md) |
| CoreAgent (100s) | [RFC-CORE-001](../../../.platonic/specs/coreagent/RFC-CORE-001-coreagent-runtime.md) runtime, [RFC-CORE-002](../../../.platonic/specs/coreagent/RFC-CORE-002-tool-interface.md) tools, [RFC-CORE-003](../../../.platonic/specs/coreagent/RFC-CORE-003-security-filesystem-policy.md) filesystem policy |
| Loop (200s) | [RFC-LOOP-001](../../../.platonic/specs/loop/RFC-LOOP-001-strangeloop-plan-execute-loop.md) Plan-Execute, [RFC-LOOP-002](../../../.platonic/specs/loop/RFC-LOOP-002-prompt-architecture.md) prompts, [RFC-LOOP-010](../../../.platonic/specs/loop/RFC-LOOP-010-langgraph-agent-loop-orchestrator.md) orchestrator |
| ContextEngine | [RFC-SDK-002](../../../.platonic/specs/sdk/RFC-SDK-002-context-engine.md) (supersedes archived RFC-200/625) |
| Protocols (300s) | [RFC-PROT-001](../../../.platonic/specs/protocol/RFC-PROT-001-protocol-registry.md) registry, memory / planner / policy / durability architecture RFCs |
| Daemon (400s) | [RFC-DAEM-001](../../../.platonic/specs/daemon/RFC-DAEM-001-event-processing.md) events, [RFC-DAEM-002](../../../.platonic/specs/daemon/RFC-DAEM-002-unified-event-naming.md) naming, [RFC-DAEM-005](../../../.platonic/specs/daemon/RFC-DAEM-005-daemon-communication-protocol.md) protocol |
| Plugins (600s) | [RFC-PLUG-001](../../../.platonic/specs/plugin/RFC-PLUG-001-plugin-extension-system.md) plugins, [RFC-PLUG-002](../../../.platonic/specs/plugin/RFC-PLUG-002-built-in-agents.md) built-in agents |

> Archived RFCs (200/203/204/300/625) live in `.platonic/archive/specs/`; old→new ID mapping is in `rfc-history.md`.

---

## See Also

- **[Core Module Overview](../core/index.md)** — Core module architecture details
- **[RFC Index](../../../.platonic/specs/rfc-index.md)** — Complete RFC catalog
- **[Implementation Guides](../../../.platonic/impl/)** — Implementation tracking
- **[User Guides](../user-guides/index.md)** — End-user documentation
- **[Debugging Guide](../howto_debug.md)** — Debug and diagnostics
