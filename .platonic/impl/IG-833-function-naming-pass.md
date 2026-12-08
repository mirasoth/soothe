# IG-833: Function naming pass — shorten verbose execute/projection names

> Implementation guide for the mechanical rename pass over the step-execution
> chain: private methods and module functions whose names restate module
> context, repeat the phase tag, or describe implementation instead of intent.
> Applied **after** IG-828/IG-830/IG-831/IG-832 so names reflect the final
> structure (several functions are deleted by those IGs, not renamed).
>
> **Crate/Module**: `soothe/sloop/engine/execute/{executor,step_wave_types,
> step_completion_report,step_predecessor_context,tool_call_enrichment,
> context_window_manager}.py`, `soothe/prompts/plan_ledger_projection.py`,
> `soothe/sloop/utils/messages.py`
> **Source**: step-execution chain review (2026-12-08), optimization O20
> **Related IGs**: IG-828 (extracts `_append_step_ledger_pair`), IG-830
> (deletes the AI-content resolvers), IG-831 (caches checkpoint ids),
> IG-832 (moves failure/budget helpers into new modules),
> development-process.md rule 19 (rename without compat aliases), code-style.md
> rule 17 (docstrings must follow the rename)
> **Language**: Python 3.11+ (no new dependencies)
> **Repos**: soothe monorepo, `packages/soothe` only

---

## 1. Overview

### 1.1 Problem

The execute chain accumulated names that restate already-knowable context:

- **Module-restating prefixes**: `tool_call_enrichment._enrich_execute_step_task_kwargs_on_message`,
  `plan_ledger_projection._apply_intent_classify_human_compaction` — the
  module name already says "enrichment" / "projection".
- **Phase-restating suffixes**: `executor._resolve_execute_step_ledger_ai_content`,
  `project_predecessor_execute_ledger_for_step` — every function in these
  modules works on the execute ledger; `execute_step_ledger` /
  `execute_ledger` carries no information.
- **Implementation-narrating names**: `_core_agent_astream_with_interrupt_resume`
  describes the mechanism (wrapper + `Command(resume=...)`), not the role
  (resumable stream). `_checkpoint_message_ids_for_thread` narrates the
  lookup instead of the result.
- **Duplicate near-names**: `_step_completion_report` vs
  `_summarize_step_completion_report` differ only by a verb prefix while
  returning entirely different things (display card vs gate+call); readers
  must open both to tell them apart.

All affected symbols are private (leading underscore) or module-internal; the
public API surface (`Executor.execute`, wire events, config) is untouched.

### 1.2 Decisions

| Decision | Choice |
|---|---|
| Strategy | Single mechanical rename pass, one commit, **no behavior changes**, no backward-compat aliases (rule 19) |
| Sequencing | Strictly after IG-828/830/831/832 land; functions those IGs delete are listed here as "deleted" and are **not** renamed |
| Scope discipline | Rename only when the module/phase context makes the dropped qualifier recoverable; never rename public entry points (`execute`, `build_strange_loop_graph`, wire event types) |
| Test alignment | Test files and their mock targets rename in the same commit; assertion strings referencing function names update |
| Docstrings | Every renamed function's docstring and `Args/Returns` references updated in the same change (rule 17) |

---

## 2. Rename Table

### 2.1 `executor.py` (private methods)

| Current | New | Rationale |
|---|---|---|
| `_execute_step_collecting_events` | `_run_step` | The 1050-line single-step runner; "collecting_events" describes an obsolete pre-parallel-queue design |
| `_core_agent_astream_with_interrupt_resume` | `_resumable_stream` | Role over mechanism |
| `_execute_stream` | `_open_stream` | Opens the CoreAgent stream; "execute" is the whole method family |
| `_checkpoint_message_ids_for_thread` | `_thread_checkpoint_ids` | Names the result; IG-831 adds the cache behind it. **Not** `_thread_message_ids` — that name is taken by the cache attribute itself (`self._thread_message_ids`) |
| `_execute_step_collecting_events` inner `_stream_and_collect` | `_collect_stream` | `stream` is already the subject |
| `_extract_final_assistant_text_from_step_messages` | `_final_hop_text` | Stays an executor method after the split; "from_step_messages" restates the only input |
| `_pre_tool_budget_assistant_text` | `_pre_budget_text` | Budget context is local |
| `_assemble_assistant_text_from_stream_messages` | `_assemble_assistant_text` | Input type obvious from signature |
| `_messages_for_last_assistant_turn` | `_last_turn_messages` | Same |
| `_prior_assistant_text_from_step_messages` | `_prior_hop_text` | Symmetric with `_final_hop_text` |
| `_strip_tool_payloads_from_fallback_output` | `_strip_tool_payloads` | IG-830 changes its signature anyway |
| `_finalize_execute_step_ledger_ai_content` | `_clean_ledger_text` | It is a one-line strip; "finalize execute step ledger ai" is four qualifiers for a `.strip()` |
| `_build_step_report_pair_content` | `_report_pair_content` | Module context carries "step" |
| `_step_completion_report` | `_step_report_card` | Returns the display card; disambiguates from the summarizer |
| `_summarize_step_completion_report` | `_summarize_step_report` | Same |
| `_step_report_outcome_content` | `_report_outcome_brief` | Same |
| `_append_parallel_wave_ledger` | *(deleted — IG-828)* | Replaced by `_append_step_ledger_pair` |
| `_resolve_execute_step_ledger_ai_content` | *(deleted — IG-830)* | Replaced by the `final_assistant_text` field; the stale test name `test_resolve_execute_step_ledger_ai_content_uses_output_fallback_ig493` is renamed in this pass |
| `_strip_tool_payloads_from_fallback_output` | *(deleted — IG-830)* | Already gone; zero references in the tree |
| `_record_execute_wave_for_finalize` | `_snapshot_wave` | It records the finalize snapshot, once |
| `_execute_parallel_waves` | `_run_waves` | Parallel is the default mode; `_execute_parallel` becomes `_run_wave` |
| `_execute_parallel` | `_run_wave` | Pair with above |
| `_collect_wave_queued_steps` | `_queued_steps` | "collect" restates the return |
| `_hydrate_dependent_steps_before_wave` | `_hydrate_dependents` | Call site is wave assembly |
| `_log_dependency_execution_residual` | `_log_residual_steps` | "execution" restates the executor |
| `_checkpoint_message_ids_for_thread` caller `_read_runtime_state` | `_aget_graph_state` | It is a thin `aget_state` wrapper |
| `_fetch_pending_interrupts_from_state` | `_pending_interrupts` | "from_state" restates the aget_state source |
| `_dispatch_idle_seconds_for_attempt` | `_idle_deadline` | `attempt` is the only parameter |
| `_dispatch_backoff_cap_seconds` | `_idle_deadline_cap` | Symmetric |
| `_tool_budget_is_cumulative` | `_budget_is_cumulative` | "tool" restates the budget field |
| `_max_parallel_tools_limit` | `_max_parallel_tools` | "limit" restates the return |
| `_step_retry_max_attempts` | `_step_attempts` | Returns the total attempt count |
| `_step_retry_backoff_delay` | `_retry_backoff` | Same family |
| `_build_step_outcome_from_stream` | `_build_outcome` | IG-830 narrows its inputs |
| `_aggregate_tool_message` (collector inner) | `_record_tool_result` | It records one tool result and reports stop |
| `_maybe_cap_subagent_tasks` (collector inner) | `_task_cap_hit` | Returns "must stop" — name should say so |
| `_apply_redispatch_breaker` | `_trip_redispatch_breaker` | It trips and returns tripped steps |
| `is_recoverable_tool_network_error` | `is_transient_error` | Stays in `sloop/utils/network_errors.py` (the single home; IG-832 imports, never moves); "recoverable tool network" is three qualifiers for one concept. Public rename, all callers in `packages/soothe` updated |
| `format_tool_network_error` | `format_transient_error` | Symmetric |

### 2.2 `step_wave_types.py`

| Current | New | Rationale |
|---|---|---|
| `all_tool_outcomes_failed` | `no_tool_succeeded` | States the actual predicate; today's name is false for the empty-list case the docstring special-cases |
| `wave_gather_slot` | `gather_slot` | Module context carries "wave" |
| `wave_gather_failed` | `gather_failed` | Same |
| `_append_parallel_stream_event` | `_fan_out_event` | The fan-out behavior is the name |
| `_first_tool_error_message` | `_first_tool_error` | "message" restates the return type |

### 2.3 `step_completion_report.py`

| Current | New | Rationale |
|---|---|---|
| `summarize_step_completion_report` | `summarize_step_report` | Module context carries the rest |

### 2.4 `step_predecessor_context.py`

| Current | New | Rationale |
|---|---|---|
| `build_prior_steps_summary_block` | `prior_steps_block` | Builder verb + "summary" restates the block |
| `build_dependent_execution_hints` | `dependent_hints` | Same |
| `predecessor_execute_in_ledger` | `has_predecessor_rows` | Predicate reads as a question |

### 2.5 `plan_ledger_projection.py`

| Current | New | Rationale |
|---|---|---|
| `project_execute_step_graph_input` | `project_execute_input` | "execute_step" + "graph" double-qualify |
| `project_predecessor_execute_ledger_for_step` | `project_predecessor_pairs` | "for_step" is the only `step` parameter |
| `project_prior_wave_execute_ledger` | `project_prior_wave_pairs` | Symmetric |
| `project_loop_messages_for_core_agent` | `project_core_agent_pairs` | "loop_messages" restates the input |
| `execute_step_ids_subsumed_by_cross_goal_completion` | `step_ids_in_completion_tail` | 46 → 26 chars, same meaning |
| `projected_ledger_has_goal_completion` | `has_completion_unit` | Module context |
| `_compact_intent_classify_human_for_projection` | `_compact_intent_human` | "for_projection" restates the module |
| `_apply_intent_classify_human_compaction` | `_compact_intent_pairs` | Caller of the above |
| `_compact_goal_completion_unit_for_projection` | `_compact_completion_unit` | Same |
| `_compact_terminal_unit_for_projection` | `_compact_terminal_unit` | Same |
| `_compact_terminal_unit_for_synthesis` | `_compact_synthesis_terminal` | Disambiguates by consumer, drops restatement |

### 2.6 `sloop/utils/messages.py`

| Current | New | Rationale |
|---|---|---|
| `tag_messages_stream_chunk_for_assistant_phase` | `tag_chunk_for_phase` | 44 → 18 chars; "messages stream chunk" is the only chunk type here |
| `tag_messages_stream_chunk_for_goal_completion` | *(deleted)* | One-line wrapper calling the above with a constant; inline at the sole call site (rule 19) |
| `loop_message_assistant_output_phase` | `assistant_phase` | "loop message" restates the module; **not** `assistant_output_phase` — that name is already taken by the public `soothe.ux.loop_stream.assistant_output_phase` |

### 2.7 `tool_call_enrichment.py` / `context_window_manager.py`

| Current | New | Rationale |
|---|---|---|
| `_enrich_execute_step_task_kwargs_on_message` | `_enrich_task_kwargs` | Module + parameter carry the rest |
| `_backfill_tool_calls_args_from_chunks` | `_backfill_args` | Same |
| `_stringify_tool_call_chunk_args_on_message` | `_stringify_chunk_args` | Same |
| `check_and_compact_if_needed` | `maybe_compact` | "check and ... if needed" is one concept |

---

## 3. Non-Goals

- No renames in `stations/`, `context/`, `prompts/graph_wrapper.py` — those
  modules were not part of this review's scope.
- No English-abbreviation shortening that loses domain precision (`pce`,
  `jev`, `dag` keep their established expansions in docstrings).
- No config key, event name, wire payload, or ledger phase renames — wire
  stability outweighs naming taste.

---

## 4. Testing

No new tests. Existing suites are the safety net:

| Suite | What it verifies |
|---|---|
| `packages/soothe/tests/unit/core/loop/engine/execute/` | renamed helpers resolved via mock targets — mock patch strings updated in the same commit |
| `packages/soothe/tests/unit/core/loop/orchestrator/` | station wiring unchanged |
| vulture via `./scripts/verify_finally.sh` | no orphaned old names, no missed call sites |

Mechanical safety: perform renames with an IDE refactor (find-all-references),
not text replace; `grep` for the old names afterwards must return zero hits in
`packages/` (including docstrings and comments).

---

## 5. Coding Plan

**Total Tasks**: 4  **Estimated Files**: ~10 modified (source + tests)

1. `executor.py` method renames (§2.1) + call-site + test mock updates.
2. `step_wave_types.py` / `step_completion_report.py` / `step_predecessor_context.py` renames (§2.2-2.4).
3. `plan_ledger_projection.py` / `messages.py` / `tool_call_enrichment.py` / `context_window_manager.py` renames (§2.5-2.7), including the `tag_messages_stream_chunk_for_goal_completion` inline.
4. Docstring sweep for stale name references; `./scripts/verify_finally.sh`;
   Cleanse → Verify → Fix.

### Verification Checklist

- [x] Zero references to any old name in `packages/` (source, tests, docstrings)
- [x] No compat alias introduced (rule 19)
- [x] Public API surface (`Executor.execute`, wire events, config keys, ledger phases) untouched
- [ ] `./scripts/verify_finally.sh` green; CHANGELOG entry added
