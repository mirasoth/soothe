# IG-845: Model fallback, unassessed close reports, and Eval evidence fidelity

> Implementation guide for the four defects exposed by the 2026-12-17 loop
> runs (`01a28334-2f45-7db2-8c30-0c68e871c93f` and sibling loops): the daemon
> ran with `router.fast` unset, so `StrangeLoop._fast_llm` was never built,
> every action close report silently degraded to `early_exit=True`, every
> boundary forced an Eval, and the Eval re-proposed continuations that
> duplicated already-landed steps until the retry budget ran out.
>
> **Crate/Module**: `packages/soothe` only —
> `sloop/strange_loop.py`, `sloop/eval/step_close_report.py`,
> `sloop/eval/outcome_preview.py` (new), `sloop/eval/coverage_gate.py`,
> `sloop/eval/eval_decision.py`, `sloop/decompose/reconcile.py`,
> `sloop/stations/decompose/root_eval.py`,
> `sloop/engine/execute/executor.py`,
> `context/models.py`, `prompts` (eval policy / verdict tool / decision).
> **Source**: daemon log evidence — repeated
> `[coverage_gate] ... No fast model available; requiring Eval`;
> `Eval continuation dedup: parent=<EVAL> dropped=1 kept=0` four times inside
> 30 s (`IWM-EVAL` / `THA-EVAL` / `XLO-EVAL`); each Eval step ran
> `main_tools=1` (only `coverage_verdict`, no verification call); eval
> envelope outcome previews surfaced the head of the output buffer and a
> trailing `write_todos` last tool.
> **Related IGs**: IG-843 (Eval/clarification loop fidelity — per-subtask
> dedup, derived_from backlinks, compact outcome preview),
> IG-840 (evidence-driven coverage gate), IG-841 (clarification answer
> authority), IG-784 (user-decision gates bypass execution steps).
> **Rules**: persistence-and-loops.md rule 15 (reentrant loop state),
> code-style.md rules 9/17/18 (no keyword heuristics — all evidence
> extraction here is structural tool-name/outcome-type classification),
> development-process.md rules 1/4/5/6 (design doc, test location,
> verification, cleanse).
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

Four defects compound into one wasted-loop pattern:

1. **Role fallback bypassed at construction.**
   `StrangeLoop.__init__` builds the fast model only inside
   `if config.router.fast:` and swallows any construction error with
   `except Exception: pass`. The model routing contract is
   `role → router.<role> → router.default`
   (`SootheConfig.resolve_model_specs` + `LLMFactory.create_chat_model`):
   `default` is mandatory and every other role falls back to it. Gating on
   `router.fast` means an unset `fast` role leaves `_fast_llm=None` even
   though `create_chat_model("fast")` would have resolved `default`
   successfully. Consequences observed:

   - coverage gate logs `No fast model available; requiring Eval` at every
     boundary (`eval_decision.py` fail-safe);
   - `assess_step_close` hits `fast_model is None` and returns the fallback
     report;
   - the goal-synthesis model silently degrades to `_fast_llm` (also `None`)
     with no warning.

2. **Silent false positive from the close-report fallback.**
   `_fail_closed_report()` returns
   `StepCloseReport(goal_portion_complete=False, early_exit=True)`. That
   fabricates an *early-exit* finding (a claim about what the worker did)
   whenever assessment is unavailable for any reason. The coverage gate
   counts `early_exit_count` from current-round close reports as hard
   evidence, so a missing fast model systematically forces an Eval at every
   boundary and the Eval sees a report indistinguishable from a
   model-produced early exit. The missing-fast-model branch logs nothing.

3. **Evidence compression looks at the wrong end of the evidence.**
   - `root_eval._compact_outcome` and
     `step_close_report._segment_outcome_preview` render
     `output_summary["first"]` — the first 300 chars of the accumulated
     stream buffer, i.e. the opening narration/tool narration — while the
     step's actual final answer lives in `output_summary["last"]` or the
     final assistant message (`_resolve_final_assistant_text` is already
     computed in the executor but only stored on the transient result, not
     on the persisted outcome).
   - `last_tool` is literally `outcomes[-1].tool_name`; when the worker's
     final action is the bookkeeping `write_todos`, the envelope hides the
     last real action/verification tool and its result.
   - `assess_step_close(final_output=...)` receives the accumulated `output`
     buffer (including tool payload lines) rather than the resolved final
     assistant text.
   - `eval_decision._step_history_table` embeds full `outcome` dicts
     (`step_input` briefs, `prior_ai_output` tails) — token cost and noise.
   - The compact outcome carries no verification-command result, so an Eval
     reading only the envelope cannot tell whether a step's edit was
     verified.

4. **Duplicate continuation re-proposal.**
   The Eval emits continuations whose scope duplicates an already executed
   step with landed evidence (files changed / verification passed). The
   structural guard (`reconcile.plan_commit_from_proposals`) drops exact
   normalized-description duplicates, but then rejects the whole proposal
   as `identical_eval_continuation`; `ReconcileNode` marks the Eval failed
   and ROOT_EVAL's retry re-runs the identical Eval — four rounds in 30 s
   with `dropped=1 kept=0`, each Eval running only `coverage_verdict`
   (`main_tools=1`). The prompt asks the Eval not to re-propose, but the
   envelope it sees lacks the executed step's landed-evidence summary, and
   an unassessed (fallback) close report is shown verbatim like a real
   model assessment.

## 2. Design

### 2.1 Role fallback at construction (`strange_loop.py`)

- Drop the `if config.router.fast:` guard. Always call
  `config.create_chat_model("fast")`; the factory's role fallback resolves
  an unset role to `router.default` (default is mandatory).
- On constructor exception, `logger.warning(..., exc_info=True)` and leave
  `_fast_llm=None` (downstream fail-safes still exist).
- `_goal_synthesis_llm` fallback to `_fast_llm` logs a warning instead of
  passing silently.

### 2.2 Unassessed close reports (`models.py`, `step_close_report.py`, `coverage_gate.py`)

- `StepCloseReport` gains `assessment_unavailable: bool = False` — producer
  metadata set only by `assess_step_close` when the structured assessment
  could not run (no fast model / structured call error). Model-validated
  reports are forced to `False` so the LLM can never forge it.
- `assess_step_close` returns
  `StepCloseReport(goal_portion_complete=False, early_exit=False, assessment_unavailable=True)`
  in both unavailable paths and logs a warning in each
  (`fast model unavailable` no longer silent; structured failure keeps its
  warning). It no longer fabricates `early_exit=True`.
- `requires_eval` stays `early_exit or deferred_items` (an unassessed report
  is not a hard trigger by itself). Because `goal_portion_complete=False`,
  `build_evidence.goal_portion_complete_all` is already `False`, so the
  deterministic clean-evidence skip cannot fire; the coverage gate decision
  chain decides.
- `build_evidence` adds `unassessed_close_report_count` (current-round
  windowed, same lineage rule as `early_exit_count`) so the decision chain
  sees the untrusted-report count as structured evidence;
  `_clean_evidence` also returns `False` when it is non-zero.

### 2.3 Outcome evidence compression (`outcome_preview.py`, `executor.py`, `root_eval.py`, `step_close_report.py`, `eval_decision.py`)

New shared module `soothe/sloop/eval/outcome_preview.py`:

- `BOOKKEEPING_TOOL_NAMES = frozenset({"write_todos"})` — structural tool
  registry names (mirrors the existing repeat-exempt allowlist); no text
  content heuristics.
- `outcome_final_answer_text(outcome)`: `final_answer` → `output_summary["last"]`
  → `output_summary["first"]` → str summary. Trailing answer first, head as
  legacy fallback.
- `outcome_action_tool_name(outcome)`: `last_action_tool.tool_name` when
  recorded, else `tool_name` only when not a bookkeeping tool.
- `outcome_landed_evidence(outcome)`: structural derived evidence
  `{file_writes, files_changed, verification}` from `landed_evidence` (new)
  or directly from primary metadata for legacy records (`type=="file_write"`
  success entities; `type=="code_exec"` exit code/success indicators).
- `render_outcome_parts(outcome, preview_cap=..., include_error=...)`: shared
  renderer used by `root_eval._compact_outcome`,
  `step_close_report._segment_outcome_preview`, and
  `eval_decision._step_history_table`.

Executor (`_build_outcome` + execute step):

- Compute `final_assistant_text` once, earlier (after outcome build inputs
  exist), record it bounded on the primary outcome as `final_answer`, and
  pass `final_output=final_assistant_text or output` to `assess_step_close`.
- `_build_outcome` records:
  - `last_action_tool` (compact dict of the last non-bookkeeping outcome)
    when the stream's final outcome is a bookkeeping tool;
  - `landed_evidence` compact `{file_writes, files_changed, verification}`
    from all outcomes when non-empty.
- `eval_decision._step_history_table` uses the shared compact renderer
  instead of dumping full outcome dicts.

### 2.4 Duplicate continuation prevention (`root_eval.py`, prompts, `reconcile.py`)

- Eval envelope per step renders: final-answer preview, last non-bookkeeping
  action tool + compact result, landed evidence (`files_changed`,
  `verification`), and marks unassessed close reports:
  `close_report={...} [UNTRUSTED: assessment unavailable ...]`.
  `_eval_lineage_lines` marks spawned unassessed children too.
- Prompts (`coverage_verdict_tool.xml`, `eval_policy_system.xml`,
  `eval_decision_system.xml`):
  - an unassessed close report is neither completion nor gap evidence —
    require one decisive verification call before relying on it;
  - if a gap's scope matches an executed step whose outcome shows landed
    evidence (files changed / verification passed), do not emit the same
    continuation; cite the evidence and mark complete or narrow the subtask
    to the actually missing scope.
- `reconcile.normalize_subtask_key` strips wrapping punctuation/backticks so
  cosmetic variants of the same title still hit the dedup base; per-subtask
  dedup over completed/decomposed action nodes stays the deterministic
  backstop.

## 3. Test Plan

- `tests/unit/core/loop/strange_loop/` (or existing model wiring tests):
  fast model constructed via factory even when `router.fast` unset (factory
  falls back to default); constructor failure logs a warning.
- `tests/unit/core/loop/decompose/test_step_close_report.py`:
  missing fast model → `early_exit is False`, `assessment_unavailable is
  True`, warning logged; structured error same; model-produced report
  forces `assessment_unavailable=False`; segment preview uses `last` when
  present.
- `tests/unit/sloop/eval/test_coverage_gate.py`: unassessed report counted
  in `unassessed_close_report_count`, not in `early_exit_count`; clean
  evidence skip blocked.
- `tests/unit/core/loop/decompose/test_eval_continuation_dedup.py`:
  envelope renders final-answer preview over head preview, skips
  `write_todos` last tool, includes landed evidence (files + verification),
  marks untrusted fallback close report; reconcile dedup still drops
  normalized duplicates and punctuation variants.
- `tests/unit/core/loop/engine/execute/` outcome tests: `_build_outcome`
  records `last_action_tool` / `landed_evidence`; executor stores
  `final_answer` and passes final assistant text to `assess_step_close`.

Verification: targeted pytest + `./scripts/verify_finally.sh`.

## 4. Implementation Notes

(Recorded after implementation — see git diff for exact lines.)
