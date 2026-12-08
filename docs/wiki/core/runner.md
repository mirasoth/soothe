---
title: "SootheRunner"
parent: Core Modules
grand_parent: Wiki
nav_order: 2
description: Protocol-orchestrated agent runner for thread lifecycle and event streaming.
---

# SootheRunner

Protocol-orchestrated agent runner for thread lifecycle and event streaming.

---

## What This Module Is

SootheRunner (`soothe.runner`) is the top-level execution coordinator. It wraps `create_soothe_agent()` with protocol pre/post-processing and yields the canonical event stream — the `(namespace, mode, data)` tuples extended with `soothe.*` custom events for protocol observability.

The runner is where all the layers meet: it resolves the checkpointer, creates the CoreAgent, dispatches to StrangeLoop, and handles thread/workspace lifecycle. It's the single entry point for protocol-orchestrated execution.

**RFC**: [RFC-001](../../../.platonic/specs/RFC-001-core-modules-architecture.md)
**Source**: `packages/soothe/src/soothe/runner/__init__.py`, `_runner_phases.py`, `_runner_strange_loop.py`, `_runner_shared.py`, `_thread_manager.py`

---

## The Mixin Decomposition

SootheRunner is composed of four focused mixins rather than a monolithic class:

| Mixin | Responsibility |
|-------|---------------|
| `PhasesMixin` | Pre-stream helpers: thread creation/resumption, workspace resolution, policy validation |
| `StrangeLoopMixin` | StrangeLoop execution: the agentic loop (RFC-201), including the daemon-dispatched single-goal path (`autopilot_job`) |

This decomposition keeps each concern in a testable, readable file. The runner itself is just the composition point — `__init__` wires everything together.

---

## The Three-Phase Execution Flow

When you call `runner.run(query)`, execution flows through three phases:

### Pre-Stream Phase

1. **Thread creation/resumption** — generates or restores a thread ID for state persistence.
2. **Workspace resolution** — resolves the thread-specific workspace path (RFC-103) via `resolve_workspace_for_stream()`.
3. **Routing classification** — a client-forced `intake_scope` (`minimal`/`simple`/`complex`) and/or `preferred_subagent` (slash routing) are mapped onto `RoutingClassification` for StrangeLoop. Unforced turns stay `None` — the decompose gate decides. There is no pre-loop intent classifier (deleted by IG-SLP-010).
4. **Checkpointer initialization** — if using PostgreSQL, the checkpointer is lazily created from the shared pool in async context.

### Agentic Loop Phase

Delegates to StrangeLoop (RFC-201) for the Plan → Execute iterative refinement loop. The runner passes execution hints (workspace, routing classification) through `config.configurable`. StrangeLoop yields progress events; the runner forwards them as `soothe.*` custom events.

### Post-Stream Phase

- **Checkpoint** — final state checkpoint via the LangGraph checkpointer.
- **Artifact storage** — run artifacts persisted via the artifact store.
- **Report generation** — final report for the thread.

---

## Lazy CoreAgent Initialization

A significant optimization: when `config.agent.runtime.lazy_core_agent` is `True`, the runner wraps CoreAgent in `LazyCoreAgent`. This defers the expensive graph compilation (tool assembly, middleware wiring, LangGraph compilation) until the first actual execution call.

The trade-off: protocol properties (`agent.memory`, `agent.planner`) may be `None` until materialization. The runner handles this by resolving planner/policy independently in `__init__` and only falling back to the agent's properties after materialization.

The runner also has a `materialize_hook` that ensures the checkpointer is initialized before the agent is used.

---

## Intent Classification — Removed

The pre-loop `IntentClassifier` stack (IG-226) was **deleted** by IG-SLP-010
(commit `0cd352e4b`): every user input now enters the StrangeLoop agent loop.
Conversational turns finish as a toolless single leaf and stream out through
LEDGER_DIRECT with a structural ROOT_EVAL skip; task turns run the normal
DISPATCH ⇄ EXECUTE stem. The `fast` model role stays — decompose, eval, and
clarification still use it.

---

## Checkpointer Lifecycle

The runner owns the checkpointer lifecycle:

- **Resolution** — `resolve_checkpointer(config)` returns either a checkpointer (SQLite) or a `(None, pool)` tuple (PostgreSQL).
- **Deferred initialization** — for PostgreSQL, the actual `AsyncPostgresSaver` is created from the `SharedCheckpointerPool` in async context (`_ensure_checkpointer_initialized()`).
- **Cleanup** — `runner.cleanup()` must be called to close PostgreSQL connection pools and SQLite ``aiosqlite`` checkpointer connections (non-daemon worker thread). This is the caller's responsibility.

The `_checkpointer_initialized` flag prevents double-initialization in concurrent async contexts. A `_context_restore_lock` (asyncio.Lock) serializes context restoration.

---

## Concurrency Control

The runner instantiates a `ConcurrencyController` from the config's concurrency policy:

```yaml
agent:
  loop:
    concurrency:
      max_parallel_steps: ...
      max_parallel_subagents: ...
      global_max_llm_calls: ...
      step_parallelism: ...
```

This controls parallelism within a single StrangeLoop — plan steps, subagents, and a runner-local LLM call budget. Goal fan-out across workers is governed by the rail engine (`engine_max_parallel_goals` on builtin rails).

---

## Rail-Governed Goal Path

The legacy in-process autonomous multi-goal loop and the standalone `soothe-autopilot` package have been **removed**. Rail-governed goals run loop-native: the daemon dispatches them through `LoopRunRequest.autopilot_job` (a `GoalDispatchEnvelope` binding a `LoopRailInterpreter`), and the runner executes one goal at a time via StrangeLoop and reports back.

---

## Model Roles

The runner resolves multiple model instances for different purposes:

- **`fast`** — decompose gate, eval, and clarification classification (falls back to disabled if unavailable)
- **`think`** — consensus loop for goal validation (RFC-204); if unavailable, completed goals fail consensus so host recovery can act (not operator suspend)
- **`default`** — CoreAgent execution and planner resolution

Each model is created in a try/except — if a role isn't configured, the runner degrades gracefully rather than failing at startup.

---

## Minimal Usage

```python
from soothe.runner import SootheRunner
from soothe.config import SootheConfig

config = SootheConfig.from_yaml_file("nano.yml")
runner = SootheRunner(config)

async for event in runner.run("Analyze the codebase"):
    process(event)  # (namespace, mode, data) stream chunks

# For PostgreSQL, always clean up:
await runner.cleanup()
```

To resume an existing thread, pass `thread_id`:
```python
async for event in runner.run("Continue analysis", thread_id="thread-123"):
    process(event)
```

---

## Event Stream

The runner yields the canonical stream format — tuples of `(namespace, mode, data)`. The stream includes:

- **LangGraph message chunks** (`mode: "messages"`) — assistant text, tool I/O
- **LangGraph updates** (`mode: "updates"`) — state transitions
- **Custom events** (`mode: "custom"`) — `soothe.*` protocol events (goal lifecycle, plan, steps, context, memory)

Custom events are built via `custom_event(data)` from the event system. See [Event System](events.md) for the full catalog and visibility rules.

---

## Gotchas

- **PostgreSQL / SQLite require `cleanup()`** — without `runner.cleanup()`, PostgreSQL leaks pool connections and SQLite leaves an ``aiosqlite`` non-daemon thread that can prevent process exit.
- **`fast` model unavailability degrades in-loop classification** — decompose/eval/clarification classification falls back to disabled; queries still run through the agentic loop (no routing loss since intake classification removal).
- **The consensus model (`think`) affects goal validation** — if unavailable, consensus fails the goal (host recovery) rather than parking it for an operator.
- **Thread workspace is per-stream** — `resolve_workspace_for_stream()` resolves a workspace for each stream, not globally. Anonymous users get ephemeral TEMP workspaces.

---

## Related

- **[Agent Factory](agent-factory.md)** — CoreAgent creation
- **[StrangeLoop](strangeloop.md)** — the agentic loop
- **[Protocol Resolver](resolver.md)** — protocol/checkpointer wiring
- **[Event System](events.md)** — the event stream
- **[Workspace Management](workspace.md)** — workspace resolution
- **[RFC-001](../../../.platonic/specs/RFC-001-core-modules-architecture.md)** — architecture spec
