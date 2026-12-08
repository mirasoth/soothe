# StrangeLoop orchestrator modules

Canonical view: [`orchestrator_modules.mmd`](orchestrator_modules.mmd).

Package: `soothe.sloop.orchestrator` (unified in IG-745). Leaf modules by concern:

| Module | Concern | Key exports |
|--------|---------|-------------|
| `builder.py` | Compile LangGraph | `build_strange_loop_graph` |
| `runner.py` | Invoke / resume | `invoke_strange_loop_graph`, `build_loop_graph_invoke_config` |
| `stations.py` | Station IDs + graph channels | live stations, `LoopGraphState`, `PLANNING_LEDGER_PHASES` |
| `routing.py` | Conditional edges | `route_after_*` (`route_after_enter`, `route_after_dispatch`, …) |
| `node_base.py` | Node lifecycle | `LoopNode`, `wrap_node`, `RouteDecision`, `GuardOutcome`, `NodeResult` |
| `runtime_context.py` | Per-run mutable bundle | `LoopRuntimeContext`, `LoopPhaseScratch` |
| `continuation.py` | Fresh / structural continuation | `is_fresh_goal`, `is_structural_continuation`, `has_prior_goal_context` |
| `phase_status.py` | Status-card emission | `emit_plan_phase_status` |
| `checkpoint.py` | Thread isolation + checkpointer | `strange_loop_thread_id`, `intake_only_invoke_config`, `core_agent_checkpointer` |

Package root (`__init__.py`) lazily exports only `LoopRuntimeContext` (import-cycle fence).

Related graph diagrams: [`strange_loop_stem.mmd`](strange_loop_stem.mmd),
[`strange_loop_graph_nodes.md`](strange_loop_graph_nodes.md),
[`strange_loop_graph.mmd`](strange_loop_graph.mmd).
