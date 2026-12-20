<div align="center">
  <img src="assets/soothe-logo.svg" alt="Soothe Logo" width="200" />

  #

  [![CI](https://github.com/mirasoth/soothe/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mirasoth/soothe/actions/workflows/ci.yml)
  [![PyPI version](https://img.shields.io/pypi/v/soothe)](https://pypi.org/project/soothe/)
  [![Python](https://img.shields.io/pypi/pyversions/soothe)](https://pypi.org/project/soothe/)

  🎥 [Watch the demo video on Vimeo](https://player.vimeo.com/video/1185023866?h=72febe1ed2) · 📖 [Documentation Wiki](https://mirasoth.github.io/soothe/)
</div>

# Soothe

**The durable runtime for autonomous agents.**

> From individual agent executions to continuously evolving autonomous systems.

Most agent frameworks focus on executing a task within a single interaction. Soothe addresses a different problem: **how to make agents operate reliably over time.** You describe *what* you want; Soothe plans, executes, verifies, and steers the work to completion — across sessions, across goals, across time.

It provides the infrastructure for agents to:

- **Pursue goals** — persistent objectives with lifecycles, dependencies, and execution plans, not strings in a prompt.
- **Maintain context** — memory, decisions, and working state preserved across sessions.
- **Execute continuously** — background workflows that recover from interruptions and resume unfinished work.
- **Verify outcomes** — steps bound to evidence, so progress is measured against results, not narration.
- **Coordinate capabilities** — models, tools, skills, subagents, and remote agents composed through one runtime.

Soothe does not replace your model or agent stack — it orchestrates them. Built on [soothe-nano](https://github.com/mirasoth/soothe-nano) (the Coding CoreAgent) and [soothe-deepagents](https://github.com/mirasoth/soothe-deepagents) (a deepagents fork with memory extensions), it adds the durable orchestration layer around agent execution.

**Build agents that don't just respond. Build agents that keep working.**

---

## Why Soothe?

An agent that can complete a task is useful. An agent that can reliably pursue an objective over hours, days, or longer is much more powerful. Soothe is designed around four capabilities:

| Capability | What it enables |
|------------|-----------------|
| **Goal-oriented autonomy** | Goals are first-class persisted entities — dependency DAGs, planning, decomposition, and progress tracking |
| **Continuous context** | Cross-session memory, working state, and execution history; context is not limited to the current model window |
| **Durable execution** | A persistent daemon, `soothe loop detach`, checkpoints, and crash recovery that bounds re-execution loss to one bundle of work per goal |
| **Governed execution** | Policy-controlled tools, least-privilege delegation, and evidence-bound steps |

Autonomy is configurable, not assumed: unattended execution is an explicit mode you opt into, with human-supervised autonomy as the default posture.

## Architecture

Soothe separates autonomous work into three execution levels, each delegating downward:

<p align="center">
  <img src="assets/soothe-arch.png" alt="Soothe system architecture" width="880" />
</p>

| Level | Question it answers | Scope | Loop pattern |
|-------|---------------------|-------|--------------|
| **01 · ContextEngine** | *What needs to be accomplished?* | Many goals as a DAG — priorities, dependencies, decomposition | Plan → Perform → Reflect |
| **02 · StrangeLoop** | *How should the goal be accomplished?* | One goal, refined step by step, backed by evidence | Plan → Execute |
| **03 · CoreAgent** | *How does the agent perform work?* | Pure execution runtime — prompts and tools, no goal awareness | Model → Tools → Model |

This separation lets the orchestration layer manage long-running objectives without coupling goal management to a particular model or tool implementation. One-way dependencies: each layer builds only on what is beneath it — soothe-nano ships independently, with no host coupling.

📖 **[Architecture guide](docs/wiki/architecture/index.md)** — module map, protocol hierarchy, data flow.

## Quick Start

**Install** the full stack (Python 3.11+):

```bash
pip install -U soothe soothe-cli soothe-daemon
```

**Start the daemon** and run your first prompt:

```bash
soothed setup          # scaffold config (interactive) — or: soothed setup --yes
soothed start          # background daemon on ws://127.0.0.1:8765
soothe -p "Summarize this repo"   # one-shot headless query
```

Or open the interactive TUI:

```bash
soothe                 # Textual TUI — slash commands, live step cards, plan panel
```

### Minimal environment configuration

Soothe runs with **no YAML config at all**. Three variables are enough for a real turn:

```bash
export OPENAI_API_KEY=sk-...                        # required
export OPENAI_BASE_URL=https://your-endpoint/v1     # OpenAI-compatible endpoint
export SOOTHE_MODEL=openai:your-model               # required unless the endpoint serves gpt-4o-mini
soothed start --foreground
```

`OPENAI_API_KEY` alone starts the daemon, but the built-in default router targets `openai:gpt-4o-mini` — set `SOOTHE_MODEL` when your endpoint does not serve it.

Add only what you actually use:

| Need | Variables |
|------|-----------|
| Role models | `SOOTHE_MODEL_FAST`, `SOOTHE_MODEL_THINK`, `SOOTHE_MODEL_IMAGE`, `SOOTHE_MODEL_OCR` (`SOOTHE_MODEL` is required alongside them) |
| Embeddings / vector memory | `SOOTHE_EMBEDDING_MODEL` + `SOOTHE_EMBEDDING_DIMENSIONS` (both required together) |
| Extra providers | `SOOTHE_PROVIDER_<NAME>__{TYPE,API_KEY,BASE_URL,MODELS,STREAMING,MAX_TOKENS,STREAM_TIMEOUT}` |
| Classifier backend | `SOOTHE_CLASSIFIER__ENABLED=true` + `TYPESAFE_API_KEY` (optional `TYPESAFE_BASE_URL`, `TYPESAFE_MODEL`) |
| Anthropic | `ANTHROPIC_API_KEY` |

YAML wins: when `~/.soothe/config/nano.yml` or `soothe.yml` defines a block, the matching env key is ignored and logged. When providers are configured explicitly, a role spec that names an unconfigured provider fails at startup; `SOOTHE_ALLOW_IMPLICIT_PROVIDER=1` restores the implicit fallback.

📖 **[Environment variables](docs/wiki/configuration-guide/environment-variables.md)** — full contract, JSON blobs, daemon vars.

### Autonomous goals (Autopilot)

Submit a long-running, rail-governed goal via the `/autopilot` slash command —
either in the TUI or headless:

```bash
# Headless — runs through the loop-native rail path
soothe -p "/autopilot hotfix fix the login bug"
soothe -p "/autopilot greenfield-system Build a REST API for inventory tracking"

# TUI — same syntax, plus a live dashboard
soothe
# inside the TUI:
/autopilot feature-dev Refactor the auth module and add tests
```

Built-in rails: `feature-dev` · `hotfix` · `greenfield-system` · `spike` · `pr-review` · `maker-checker`.
Omit the rail name and Soothe auto-picks one from the catalog.

Watch live jobs, goals, and step DAGs in the TUI's `/context` modal — an
htop-style dashboard ported from the classic `top` view (toggle views with
`a` / `s` / `l` / `d`, scroll with `j`/`k`).

📖 **[Quick Start guide](docs/wiki/getting-started/Quick-Start.md)** — Helm, local daemon, production stack, first prompt.

### Language clients

| | Package | Latest |
|--|---------|--------|
| Python | [`soothe-client-python`](https://pypi.org/project/soothe-client-python/) | [![PyPI](https://img.shields.io/pypi/v/soothe-client-python.svg)](https://pypi.org/project/soothe-client-python/) |
| TypeScript | [`@mirasoth/soothe-client`](https://www.npmjs.com/package/@mirasoth/soothe-client) | [![npm](https://img.shields.io/npm/v/@mirasoth/soothe-client.svg)](https://www.npmjs.com/package/@mirasoth/soothe-client) |
| Go | [`soothe-client-go`](https://github.com/mirasoth/soothe-client-go) | [![Go](https://img.shields.io/github/v/release/mirasoth/soothe-client-go?label=go)](https://github.com/mirasoth/soothe-client-go/releases) |
| Rust | [`soothe-client`](https://crates.io/crates/soothe-client) | [![crates.io](https://img.shields.io/crates/v/soothe-client.svg)](https://crates.io/crates/soothe-client) |

📖 **[Clients guide](docs/wiki/clients.md)** — install, API tiers, protocol notes.

---

## Built for Developers

Soothe is an extensible runtime, not a closed agent application:

- **Model agnostic** — OpenAI, OpenAI-compatible endpoints, and vLLM, with configurable router profiles (default / fast / think).
- **Tool extensibility** — native tools, skills, MCP servers, and plugins (`@tool`, `@subagent`, `@plugin`).
- **Agent composition** — built-in subagents (planner, deep_research, browser_use, veritas) and remote agents via the ACP channel.
- **Multiple clients** — Python, TypeScript, Go, and Rust over one schema-validated WebSocket protocol.
- **Flexible persistence** — SQLite for development; PostgreSQL with pgvector for production.
- **Rail-guided workflows** — declarative LoopRails pipelines for plan → implement → review → QA.

| Category | Supported integrations |
|----------|------------------------|
| Model providers | OpenAI, OpenAI-compatible endpoints (OpenRouter, vLLM, local), Ollama |
| Agent foundation | soothe-nano / deepagents / LangChain / LangGraph |
| Tools & skills | Native tools, MCP servers, semantic skill discovery |
| Remote agents | ACP (native channel) · A2A, LangGraph remote graphs (planned) |
| Persistence | SQLite (dev), PostgreSQL + pgvector (prod) |
| Interfaces | CLI, TUI, HTTP, WebSocket, ACP · chat channels (Slack, Telegram, Discord, and more) |
| SDKs | Python, TypeScript, Go, Rust |
| Deployment | Local daemon, Docker / Kubernetes via Helm |

## Ecosystem

Soothe is the center of a small, focused ecosystem. Each project has one job:

### Core dependencies (PyPI)

| Project | What it is |
|---------|------------|
| [**soothe-nano**](https://github.com/mirasoth/soothe-nano) | The Coding CoreAgent — a batteries-included deepagents stack (tools, skills, MCP, backends). The foundation Soothe builds on. |
| [**soothe-deepagents**](https://github.com/mirasoth/soothe-deepagents) | A deepagents fork with `MemoryMiddleware` and host-friendly extensions. Leaf dependency. |
| [**soothe-sdk**](https://github.com/mirasoth/soothe-sdk) | Shared wire contracts — event types, display contracts, plugin protocols. Consumed by every Soothe package and language client. |

### Monorepo packages (this repo)

| Package | PyPI | Role |
|---------|------|------|
| `soothe` | [`soothe`](https://pypi.org/project/soothe/) | Core runtime — StrangeLoop, ContextEngine, LoopRails, runner, protocols |
| `soothe-cli` | [`soothe-cli`](https://pypi.org/project/soothe-cli/) | `soothe` command — Typer CLI + Textual TUI |
| `soothe-daemon` | [`soothe-daemon`](https://pypi.org/project/soothe-daemon/) | `soothed` command — WebSocket/HTTP server, cron, Autopilot dispatch |

## Roadmap & Benchmarks

| Status | Milestone |
|--------|-----------|
| ✅ | **Single-Session Autonomy** — end-to-end goal execution |
| ✅ | **Cross-Thread Continuity** — persistent context across threads |
| ✅ | **Multi-Goal Orchestration** — interdependent long-horizon workflows |
| ✅ | **LoopRails** — declarative rail-governed pipelines (merged into `soothe` core) |
| ⏳ | **Remote agent interop** — A2A peers and LangGraph remote graphs over the uniform delegation envelope |
| ⏳ | **Benchmark reproduction** — [compiler experiment](https://github.com/anthropics/claudes-c-compiler) |

Reproducible behavior and performance benchmarks live in [`benchmarks/`](benchmarks/README.md) — workspace injection, subagent selection, daemon endpoints, security verification, and alert-pipeline latency SLOs.

## Documentation

The full wiki lives at **[mirasoth.github.io/soothe](https://mirasoth.github.io/soothe/)** — start there, or jump straight to a topic:

- **Get started** — [Quick Start](docs/wiki/getting-started/Quick-Start.md) · [Installation](docs/wiki/getting-started/Installation.md) · [Configuration](docs/wiki/configuration-guide/) · [CLI Reference](docs/wiki/cli-reference.md) · [TUI Guide](docs/wiki/tui-guide.md)
- **Go autonomous** — [Autonomous Mode](docs/wiki/autonomous-mode.md) · [LoopRails catalog](packages/soothe/src/soothe/rails/builtin_rails/README.md) · [Language clients](docs/wiki/clients.md)
- **Go deep** — [Architecture](docs/wiki/architecture/index.md) · [RFCs](.platonic/specs/) · [CHANGELOG](CHANGELOG.md) · [AGENTS.md](AGENTS.md)

## License

MIT
