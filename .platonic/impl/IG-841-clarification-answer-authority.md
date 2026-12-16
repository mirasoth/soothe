# IG-841: Human clarification answers as authoritative goal scope

> Implementation guide for making a human's clarification answer durable and
> authoritative across the resume boundary, the coverage audit, and the
> follow-on handoff.
>
> **Crate/Module**: `packages/soothe` only —
> `sloop/orchestrator/stations.py`, `sloop/stations/sidecars/await_user.py`,
> `sloop/stations/decompose/root_eval.py`, `sloop/stations/decompose/dispatch.py`,
> `sloop/orchestrator/runtime_context.py`, `sloop/eval/verdict_tool.py`,
> `context/decomposition.py`, `prompts/fragments/eval/eval_policy_system.xml`,
> `prompts/fragments/eval/coverage_verdict_tool.xml`
> **Source**: loop 0ac1 incident — the operator answered "Review more broadly"
> to a coverage-gate question; the goal finalized without doing that review.
> **Related IGs**: IG-839 (interaction-mode authority and follow-on durability),
> IG-840 (evidence-driven coverage gate), IG-809 (structured verdict stability)
> **Rules**: persistence-and-loops.md rule 15 (reentrant loop state),
> code-style.md rule 9 (no keyword/regex heuristics),
> development-process.md rules 4/5/6 (test location, verification, cleanse)
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

Three compounding defects let a human directive vanish:

1. **Answer loses authority at the resume boundary.** `await_user` returns
   `result["clarification_history"]`, but `LoopGraphState` has no such channel —
   the write is dropped. `root_eval._eval_envelope` therefore gets `None`, and
   the "PRIOR CLARIFICATIONS … use the answers to decide coverage or emit
   remaining_subtasks that implement the chosen approach" instruction never
   reaches the Eval. The answer reaches the agent only as an `ask_user` tool
   result, indistinguishable from a routine clarification reply.
2. **`coverage_verdict(complete=true)` is trusted unconditionally.**
   `_eval_verdict_complete` reads only the `complete` boolean. With the prior
   Q&A missing, the Eval policy's "reject drive-by improvements" boundary makes
   the deferred broader review "out of scope" and the goal finalizes.
3. **The safety net expires too early.** `_drop_stale_handoff_stash` treats
   *any* claim beyond the answer-time step snapshot as "the answer spawned
   work" — including an assessment-only Eval step. `_answered_follow_on` then
   cannot mint the user-confirmed follow-on.

## 2. Design

### 2.1 Durable channel (Rule 15)

Add `clarification_history: list[dict[str, Any]] | None` to `LoopGraphState`.
`await_user` already returns the history under that key; now the graph
checkpointer persists it. `root_eval` reads the channel first, falling back to
`ctx.loop_state.clarification_history` (the inline-gate path writes there).
`_graph_flags` clears the channel on a fresh invocation so a prior goal's Q&A
never leaks into a new goal.

### 2.2 Authoritative envelope

`_format_prior_clarifications` distinguishes `source == "human"` answers:
they are an **in-scope goal extension**, not a re-ask candidate. The section
tells the Eval to emit `remaining_subtasks` implementing the chosen option when
the step history does not already show that work. The Eval policy gains a
matching rule: a human-answered clarification is part of the goal's scope.

### 2.3 Verdict acknowledgment (structured, no heuristics)

`CoverageVerdict` gains `acknowledged_human_directives: list[str]` — the Q&A
identifiers the verdict accounted for when deciding `complete=true`. The
`coverage_verdict` tool args and description expose the same field; the envelope
lists the identifiers (e.g. `H1`). `_eval_verdict_complete` rejects a
`complete=true` verdict that omits any outstanding human directive, so the
goal re-audits instead of finalizing. No keyword/regex content judgment: the
identifiers are structured list membership checks.

### 2.4 Handoff expiry

`_drop_stale_handoff_stash` takes `claimed_kinds` and only counts non-eval
claims. An Eval dispatch is assessment-only, so the stash survives it and
`_answered_follow_on` can still mint the follow-on if the goal finalizes.
The stash is also widened to `ORIGIN_COVERAGE_GATE` human answers, which is
the origin of the 0ac1 directive.

### 2.5 Regression test

`packages/soothe/tests/unit/core/loop/decompose/` gains a test for
resume → human directive answer → deferred close report → Eval
`complete=true` → not finalize, plus envelope/acknowledgment/expiry unit tests.

## 3. Verification

`./scripts/verify_finally.sh` green; no new dependencies; config unchanged.
