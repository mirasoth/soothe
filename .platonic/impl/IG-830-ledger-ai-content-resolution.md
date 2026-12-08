# IG-830: Execute ledger AI-content resolution hardening

> Implementation guide for hardening `_resolve_execute_step_ledger_ai_content`:
> fix the tool-payload leak in the fallback output stripper, replace the
> class-name-suffix type check with `isinstance`, and converge the three-layer
> content fallback into a single stream-collector-produced field.
>
> **Crate/Module**: `soothe/sloop/engine/execute/executor.py`
> (`_stream_and_collect`, `_strip_tool_payloads_from_fallback_output`,
> `_resolve_execute_step_ledger_ai_content`), `soothe/sloop/utils/messages.py`
> **Source**: step-execution chain review (2026-12-08), findings B3 (medium),
> B9 (low), optimization O17
> **Related IGs**: IG-493 (ledger-only final assistant text), IG-542, IG-827
> (step report field), IG-828 (per-step ledger writes)
> **Language**: Python 3.11+ (no new dependencies)
> **Repos**: soothe monorepo, `packages/soothe` only

---

## 1. Overview

### 1.1 Problem

The ledger AI body for an `execute_step` row is resolved by a three-layer
fallback (`executor.py:2024-2066`):

1. final assistant text from the last CoreAgent hop;
2. `hit_tool_budget` → assistant text from the hop preceding the budget-tripping
   `ToolMessage`;
3. accumulated `output` buffer with tool-payload lines stripped.

Layer 3 has a real defect (**B3**): the stream collector appends **truncated**
tool text into the `chunks` buffer — `preview(text_out, first=N//2, last=N//2)`
when the tool output exceeds `tool_output_max_chars` (`executor.py:4065-4072`)
— while `_strip_tool_payloads_from_fallback_output` (2111-2116) strips lines by
**exact match against the full `ToolMessage` content** held in `messages`. For
any tool output larger than the cap the lines cannot match, so raw tool payload
lines (file dumps, command output) leak verbatim into the ledger AI row, where
`last_ledger_ai_content` / `last_step_output_content` can surface them to the
user as goal output.

Additionally, `compact_execute_ai_message` and its call site select AIMessage
subclasses by name suffix — `type(msg).__name__.endswith("AIMessage")`
(`messages.py:32` and `:80`). `LoopAIMessage` is a real `AIMessage` subclass;
the string check is fragile and unnecessary (**B9**).

### 1.2 Decisions

| Decision | Choice |
|---|---|
| B3 fix | Strip against the **same truncated lines the collector appended**: `_stream_and_collect` records every line it appends to `chunks` from tool results (post-truncation) into a `tool_payload_lines: set[str]`, emitted as `tool_payload_lines: frozenset[str]` on the finalized `_StreamCollectChunk`; the stripper consumes that set instead of re-deriving lines from `messages` |
| Fallback shape | The chunk gains `tool_payload_lines: frozenset[str]` (in addition to existing fields); `_ExecuteStepResult` carries `final_assistant_text: str`; `_strip_tool_payloads_from_fallback_output` becomes `_strip_tool_payloads(output, tool_payload_lines=...)` (drops the `step_messages` parameter) |
| Layer convergence (O17) | One canonical `final_assistant_text` per step (last-hop text, budget-pre-hop text, or payload-stripped buffer). **Decision point**: `_execute_step_collecting_events`, after the continuation/retry merges — a single collector call cannot decide, because token-continuation runs `_stream_and_collect` once per hop and the step-level answer spans merged messages/output/budget. The collector contributes the recorded `tool_payload_lines` (unioned across calls); `_resolve_execute_step_ledger_ai_content` is replaced by `_resolve_final_assistant_text(messages, output, hit_tool_budget, tool_payload_lines)`. The two former resolve sites (`_append_step_ledger_pair`, `_build_step_report_pair_content`) read `result.final_assistant_text` directly. `_update_prior_progress` keeps its own excerpt logic — it never used the resolver and is not a resolve site |
| Type check (B9) | `isinstance(msg, AIMessage)` in both `compact_execute_ai_message` and `_record_ledger_message`; the name-suffix check is deleted (rule 19) |
| Pre-budget text | `hit_tool_budget` still selects the pre-ToolMessage hop text, but the selection happens at the single post-merge decision point (budget state is step-level) rather than by re-scanning `messages` at pair-build time |

### 1.3 Constraints

- Ledger content for all existing paths must be **byte-identical** except for
  the B3 leak fix (verified by golden tests on existing fixtures).
- `messages` continues to be collected for token metrics, outcome metadata and
  tool-call aggregation — only the *content resolution* role moves into the
  collector.
- No keyword/regex heuristics introduced (rule 9): stripping is exact-line
  matching against collector-recorded lines, unchanged in spirit.
- IG-827's `step_report` field, `execute_ai_ledger_max_tokens` trimming, and
  `compact_execute_ai_message` `model_copy` behavior unchanged.

---

## 2. Implementation Details

### 2.1 `_stream_and_collect`

- Maintain `tool_payload_lines: set[str]`: at both tool-text append sites
  (`_aggregate_tool_message` and the subgraph `iter_namespaced_tool_messages`
  loop), every appended tool text — truncated or not — contributes its
  non-empty stripped lines. Emitted on the finalized `_StreamCollectChunk` as
  `tool_payload_lines: frozenset[str]`.

### 2.2 `_execute_step_collecting_events` / resolve sites

- `tool_payload_lines` accumulates across all `_stream_and_collect` calls
  (continuation hops and action retries), alongside `messages`/`output`.
- After the merges, `_resolve_final_assistant_text(messages, output,
  hit_tool_budget, tool_payload_lines)` decides once: last-hop AI text →
  pre-budget hop text → payload-stripped buffer. The value is stored on
  `_ExecuteStepResult(final_assistant_text=...)` at all three construction
  sites (main, graph-recursion, failure).
- `_append_step_ledger_pair` and `_build_step_report_pair_content` read
  `result.final_assistant_text`; `_resolve_execute_step_ledger_ai_content`
  and the message-scanning stripper variant are deleted (no compat alias).
- `_extract_final_assistant_text_from_step_messages` and
  `_pre_tool_budget_assistant_text` stay as the resolver's building blocks.

### 2.3 `messages.py`

```python
if not isinstance(msg, AIMessage):      # replaces name-suffix check
    return msg
```

in `compact_execute_ai_message`, and the same replacement at the
`_record_ledger_message` gate. Import `AIMessage` at module top (already
imported).

---

## 3. Testing

| Test file | Scope |
|---|---|
| `tests/unit/core/loop/engine/execute/test_ledger_ai_content.py` (new) | oversized tool output: stripped buffer contains no tool payload lines (the B3 regression); budget-cut path returns pre-hop text; normal path returns last-hop text unchanged |
| `tests/unit/core/loop/engine/execute/test_stream_collect_chunk.py` (new) | finalized chunk carries `final_assistant_text` + `tool_payload_lines`; delta-vs-block assembly unchanged |
| `tests/unit/core/loop/utils/test_compact_execute_ai_message.py` (update) | `LoopAIMessage` and plain `AIMessage` both trimmed; `HumanMessage` untouched |
| `tests/unit/core/loop/engine/execute/test_step_report_ledger_field.py` (update) | ledger pair content equals `result.final_assistant_text` |
| golden fixtures (existing projection/ledger tests) | content byte-identical on all non-leak paths |

---

## 4. Coding Plan

**Total Tasks**: 4  **Estimated Files**: 2 modified + 2 new test files

1. Collector-side `tool_payload_lines` recording + `final_assistant_text`
   decision (moves last-hop / pre-budget / stripper logic in).
2. `_ExecuteStepResult` field plumbing; replace all three resolve call sites;
   delete superseded methods.
3. `isinstance` fix in `messages.py`.
4. Tests + `./scripts/verify_finally.sh`, Cleanse → Verify → Fix.

### Verification Checklist

- [ ] Oversized tool output no longer leaks into ledger AI content
- [ ] Non-leak ledger content byte-identical (golden tests)
- [ ] `_resolve_execute_step_ledger_ai_content` and the message-scanning stripper deleted; single resolution point
- [ ] No `endswith("AIMessage")` remains in `sloop/utils/messages.py`
- [ ] `./scripts/verify_finally.sh` green; CHANGELOG entry added
