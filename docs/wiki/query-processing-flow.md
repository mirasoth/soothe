---
title: "User Query Processing Flow"
parent: Wiki
nav_order: 10.1
description: >-
  How a user query flows through Soothe from CLI entry to final response, covering the runner and StrangeLoop engine.
---

# User Query Processing Flow

This document describes how a user query flows through Soothe from CLI entry to final response.

**Repository layout:** The runner lives under `packages/soothe/src/soothe/runner/` and the StrangeLoop engine under `packages/soothe/src/soothe/sloop/`. The CLI Typer app lives under `packages/soothe-cli/src/soothe_cli/`.

## Overview

```
User Input → CLI Entry → Daemon → Runner → Planning → Agent Execution → Response
```

## 1. Entry Points

### CLI Entry

The CLI supports two primary modes:

```
soothe -p "query"     →  Headless mode (single query)
soothe                →  TUI mode (interactive)
```

**Flow:**
```
main.py:main()
    ↓
run_cmd.py:run_impl()
    ↓
┌─────────────┐
│ --no-tui?   │
└─────────────┘
    ↓           ↓
   YES         NO
    ↓           ↓
headless.py   run_tui()
    ↓
run_headless()
```

**Key files:**
- `packages/soothe-cli/src/soothe_cli/cli/main.py` — Typer app entry point
- `packages/soothe-cli/src/soothe_cli/cli/commands/run_cmd.py` — `run_impl()` routing logic
- `packages/soothe-cli/src/soothe_cli/cli/execution/headless.py` — Headless execution

### Daemon Connection

In headless mode, the system checks for a running daemon:

```
run_headless()
    ↓
SootheDaemon._is_socket_live()?
    ↓              ↓
   YES            NO
    ↓              ↓
Connect via    Auto-start daemon
DaemonClient      ↓
    ↓         daemon.py:auto-start daemon
run_headless_via_daemon()
```

**Key files:**
- `packages/soothe-cli/src/soothe_cli/cli/execution/daemon.py` — Daemon client interaction

## 2. Daemon Processing

The daemon server handles incoming queries:

```
DaemonClient.send_new_thread(text, thread_id)
    ↓
DaemonServer._handle_transport_message()
    ↓
_handle_client_message()
    ↓
┌────────────────────┐
│ Message Type:       │
│ - "input"           │ → _run_query()
│ - "resume_thread"   │ → Resume existing thread
│ - "interrupt"       │ → Handle interrupt
└────────────────────┘
    ↓
_run_query()
    ↓
SootheRunner.astream(text, thread_id, ...)
    ↓
Broadcast events → EventBus → Subscribed clients
```

**Key files:**
- `packages/soothe-daemon/src/soothe_daemon/server/core.py` — `SootheDaemon` class
- `packages/soothe-daemon/src/soothe_daemon/server/handlers.py` — Query handling logic
- `packages/soothe-daemon/src/soothe_daemon/event/bus.py` — Event routing (EventBus)

## 3. Runner Orchestration

`SootheRunner.astream()` is the central orchestration point:

```
SootheRunner.astream(text, thread_id, preferred_subagent, intake_scope)
    ↓
┌─────────────────────────────────────┐
│  Routing classification (forced)    │
│  intake_scope / preferred_subagent  │
│  → RoutingClassification or None    │
└─────────────────────────────────────┘
                 ↓
    ┌────────────┼────────────┐
    ↓            ↓            ↓
autopilot_job  wired        default
    ↓          subagent      ↓
    ↓            ↓            ↓
worker loop   delegate   _run_strange_loop()
```

There is no pre-loop intent classification (IG-SLP-010 deleted the
`IntentClassifier` / quiz fast path). Every query enters the StrangeLoop
loop; conversational turns finish as a toolless single leaf.

**Routing Logic:**

| Condition | Path | Description |
|-----------|------|-------------|
| `autopilot_job` specified | Worker | Daemon-dispatched goal execution |
| `preferred_subagent` (slash routing) | Delegate | Direct intake-only specialist invocation |
| Default | Agentic Loop | Iterative observe-act-verify |

**Key files:**
- `packages/soothe/src/soothe/runner/__init__.py` — Runner package entry
- `packages/soothe/src/soothe/runner/_runner_strange_loop.py` — Agentic loop

## 4. Agentic Loop (RFC-624)

The default execution mode follows an iterative observe-act-verify cycle:

```
┌─────────────────────────────────────────────────────┐
│                  AGENTIC LOOP                       │
│          (max_iterations: default 99)              │
└─────────────────────────────────────────────────────┘
                        │
         ┌──────────────┼──────────────┐
         ↓              ↓              ↓
    ┌─────────┐   ┌──────────┐   ┌───────────┐
    │ OBSERVE │ → │   ACT    │ → │  VERIFY   │
    └─────────┘   └──────────┘   └───────────┘
         │              │              │
         ↓              ↓              ↓
    - Context      - Plan         - Reflect
      projection     creation      on results
    - Memory        - Agent       - Should
      recall         execution     continue?
    - Classify     - Tools
```

### Observe Phase

```python
# _run_strange_loop()
- Context projection from context ledger
- Memory recall from memory backend
```

### Act Phase

```python
# StrangeLoop graph (packages/soothe/src/soothe/sloop/strange_loop.py)
- DISPATCH claims ready CE steps (RFC-904)
- EXECUTE runs CoreAgent thread waves; threads may call decompose_task
- Multi-step DAG via packages/soothe/src/soothe/sloop/engine/execute/executor.py
```

### Verify Phase

```python
# ROOT_EVAL
- Action-tree green → finalize (or Eval step when required, RFC-905)
- Gap → re-dispatch
```

**Key files:**
- `packages/soothe/src/soothe/runner/_runner_strange_loop.py` — Agentic loop
- `packages/soothe/src/soothe/runner/_runner_phases.py` — Phase helpers

## 5. Planning (StrangeLoop — no host planner)

Planning is implemented inside **StrangeLoop**, not a separate `cognition/planning` package. The host `LLMPlanner` was deleted (IG-753); `resolve_planner()` returns `None`. Decomposition is owned by the CE StepDAG: DISPATCH claims ready steps, threads call executor-bound `decompose_task`, and RECONCILE commits proposals (RFC-904).

Routing happens earlier in **`SootheRunner`**: a client-forced `intake_scope` /
`preferred_subagent` maps onto `RoutingClassification`; unforced turns enter
the loop unclassified (the decompose gate decides). Historical
**AutoPlanner / SimplePlanner / ClaudePlanner** routers and the pre-loop
intent classifier have been removed (IG-150 consolidation; IG-SLP-010).

### Plan structure (conceptual)

`PlanResult` / `AgentDecision` still expose DAG-shaped work:

```python
class Plan(BaseModel):
    steps: list[PlanStep]

class PlanStep(BaseModel):
    id: str
    description: str
    execution_hint: str | None
    depends_on: list[str] = []  # DAG dependencies
```

**Key files:**
- `packages/soothe/src/soothe/sloop/stations/decompose/dispatch.py` — DISPATCH station
- `packages/soothe/src/soothe/sloop/decompose/reconcile.py` — proposal reconciliation
- `packages/soothe/src/soothe/sloop/state/schemas.py` — `PlanResult`, `AgentDecision`

## 6. Step Execution (DAG-based)

Multi-step plans are executed inside **StrangeLoop** (RFC-220): the compiled graph’s
execute phase uses `StepScheduler` / `Executor` to respect DAG dependencies and
optional parallelism. Each ready step is run as a **CoreAgent** `astream` turn with
LangGraph interrupt auto-resume in `Executor._core_agent_astream_with_interrupt_resume`.

```
StrangeLoop graph (execute_steps)
    ↓
Executor: StepScheduler(plan)  →  Build DAG from depends_on
    ↓
ready_steps = scheduler.ready_steps(limit, parallelism)
    ↓
Single step OR asyncio.gather for parallel steps
    ↓
CoreAgent.astream(stream_input, ...)  (+ interrupt auto-resume loop)
    ↓
PlanStepCompletedEvent / PlanStepFailedEvent (protocol events)
```

### Parallel Execution

Steps with no dependencies run in parallel:

```
Step A (no deps) ─┬─→ Step C (depends on A, B)
Step B (no deps) ─┘

Execution: A + B parallel, then C
```

**Key files:**

- `packages/soothe/src/soothe/sloop/engine/executor.py` — execute waves, DAG batches, CoreAgent streaming
- `packages/soothe/src/soothe/sloop/cognition/plan_dag_normalizer.py` — DAG normalization
- `packages/soothe/src/soothe/sloop/state/schemas.py` — `LoopState`, step ledger metadata

## 7. Agent Execution

### CoreAgent streaming (execute phase)

Execute steps stream the compiled LangGraph agent via `CoreAgent.astream` (see
`Executor._core_agent_astream_with_interrupt_resume` for interrupt / resume). The graph input
dict carries messages plus optional `workspace`, `git_status`,
`routing_classification`, and related fields for middleware and system-prompt XML
injection (RFC-104).

```python
# Executor builds graph input (simplified)

stream_input = {
    "messages": messages,
    "workspace": workspace,
    "git_status": git_status,
    "routing_classification": routing_classification,
}

async for chunk in core_agent.astream(
    stream_input,
    stream_mode=["messages", "updates", "custom"],
    subgraphs=True,
):
    # On __interrupt__, Executor auto-resumes in-process (approve tools / empty ask_user)
    yield chunk
```

### Event Types

| Mode | Content |
|------|---------|
| `messages` | AI messages, tool calls |
| `updates` | State updates |
| `custom` | Protocol events |

**Key files:**
- `packages/soothe/src/soothe/sloop/engine/executor.py` — CoreAgent streaming for execute waves
- `packages/soothe/src/soothe/coreagent/_builder.py` — CoreAgent factory

## 8. Response Streaming

Events flow back to the client through the daemon:

```
agent.astream() yields (namespace, mode, data)
    ↓
Runner yields events
    ↓
Daemon._run_query() receives events
    ↓
_broadcast(event_msg)
    ↓
EventBus.publish(topic="loop:{loop_id}")
    ↓
Subscribed client sessions receive event
    ↓
Transport.send() to client
    ↓
CLI EventProcessor + Renderer
    ↓
Output to stdout/stderr
```

### Client Event Handling

```python
# In CLI/TUI
async for event in daemon_client.subscribe_thread(thread_id):
    match event["type"]:
        case "status":
            # idle, running, stopped
        case "event":
            namespace = event["namespace"]
            mode = event["mode"]
            data = event["data"]
            # Render based on event type
```

## 9. Autonomous Mode (RFC-222 revised)

The legacy in-process autonomous multi-goal loop has been **removed**
(RFC-222 Phase D). Autopilot is daemon-owned: goals dispatched by the daemon
arrive through `LoopRunRequest.autopilot_job` and route to the single-goal
worker path (`_run_autopilot_job`, overridden by the daemon runner subclass).

```
astream(autopilot_job=...)
    ↓
_run_autopilot_job()
    ↓
Single StrangeLoop goal run (hydrated from the dispatch bundle)
    ↓
GoalCompletedEvent / GoalFailedEvent
    ↓
FinalReportEvent
```

**Key files:**
- `packages/soothe/src/soothe/runner/__init__.py` — `astream` dispatch + worker hook
- `packages/soothe/src/soothe/runner/_runner_strange_loop.py` — StrangeLoop execution

## 10. Event Flow Summary

```
User Query
    │
    ▼
┌─────────────┐
│ CLI Entry   │  main.py → run_impl()
└─────────────┘
    │
    ▼
┌─────────────┐
│ Daemon      │  Client → Server → _run_query()
└─────────────┘
    │
    ▼
┌─────────────┐
│ Runner      │  SootheRunner.astream()
└─────────────┘
    │
    ▼
┌─────────────┐
│ Classify    │  Forced routing only (intake_scope / preferred_subagent)
└─────────────┘
    │
    ▼
┌─────────────┐
│ Plan        │  StrangeLoop DISPATCH / decompose_task (RFC-904)
└─────────────┘
    │
    ▼
┌─────────────┐
│ Execute     │  Single step or DAG parallel
└─────────────┘
    │
    ▼
┌─────────────┐
│ Stream      │  agent.astream() → events
└─────────────┘
    │
    ▼
┌─────────────┐
│ Respond     │  EventBus → Client → stdout
└─────────────┘
```

## Quick Reference

### Key files (quick reference)

| Area | File | Purpose |
|------|------|---------|
| CLI | `packages/soothe-cli/src/soothe_cli/cli/main.py` | Entry point |
| CLI | `packages/soothe-cli/src/soothe_cli/cli/commands/run_cmd.py` | Run command |
| CLI | `packages/soothe-cli/src/soothe_cli/cli/execution/headless.py` | Headless mode |
| Daemon | `packages/soothe-daemon/src/soothe_daemon/server/core.py` | Daemon server |
| Daemon | `packages/soothe-daemon/src/soothe_daemon/server/handlers.py` | Query handling |
| Runner | `packages/soothe/src/soothe/runner/__init__.py` | Runner package |
| Runner | `packages/soothe/src/soothe/runner/_runner_strange_loop.py` | Agentic loop |
| Runner | `packages/soothe/src/soothe/runner/_runner_phases.py` | Pre-stream (thread, checkpointer init) |
| Planning | `packages/soothe/src/soothe/sloop/stations/decompose/dispatch.py` | DISPATCH station (RFC-904) |
| Agent | `packages/soothe/src/soothe/coreagent/builder.py` | CoreAgent factory (`AgentBuilder`, `create_soothe_agent`) |

### RFC References

- [RFC-201](../../.platonic/specs/loop/RFC-LOOP-001-strangeloop-plan-execute-loop.md) — StrangeLoop plan–execute (observe / act / verify)
- [RFC-624](../../.platonic/specs/sdk/RFC-SDK-002-context-engine.md) — Autonomous goal management (ContextEngine)
- [RFC-200](../../.platonic/archive/specs/RFC-200-autonomous-goal-management.md) — Autonomous goal management (archived, superseded by RFC-624)
- [RFC-604](../../.platonic/specs/loop/RFC-LOOP-021-reason-phase-robustness.md) — Two-phase plan assess and generation (`LLMPlanner`)
- [RFC-450](../../.platonic/specs/daemon/RFC-DAEM-005-daemon-communication-protocol.md) — Daemon communication