# IG-839: Interaction-Mode Authority and Follow-On Durability

**RFC**: [RFC-LOOP-031](../specs/loop/RFC-LOOP-031-interaction-mode-authority-and-follow-on-durability.md)
**Date**: 2026-12-12
**Status**: Implemented (verification green; changes uncommitted)
**Source analysis**: `.platonic/drafts/2026-12-12-interaction-mode-state-machine-analysis.md` (r2)

Task list mapping the analysis findings (P0/P1/P2) to RFC decisions.

---

## T1 — Resume turns inherit the persisted goal mode (D1, D2) — P0-1, P0-2

- [x] `sloop/orchestrator/runner.py`: on every resume path (clarification resume,
      orphan `goto`, static-breakpoint resume) copy the snapshot channel
      `interaction_mode` onto `ctx.interaction_mode` before `ainvoke`.
      (`_inherit_persisted_interaction_mode`; the static-breakpoint branch now
      reads the snapshot once and derives both the pending nodes and the mode.)
- [x] `runner/_runner_strange_loop.py`: when the turn resumes
      (`clarification_answer` / `clarification_answers` / `resume_interrupted`),
      read the persisted channel value from the attached checkpointer **before**
      `_materialize_core_agent`, and use it for graph selection, the live-mode
      bookkeeping and `run_with_progress(interaction_mode=…)`.
      (`_persisted_goal_interaction_mode` + `_NO_PERSISTED_MODE` sentinel; graph
      selection is now always `core_agent = await self._materialize_core_agent(
      interaction_mode)`.)
- [x] Fail open to the wire mode on read errors (warn).
- [x] Tests: context inheritance per resume branch; graph selection on an
      `ask` goal answered under a sticky `auto` composer.

## T2 — `ask` routing guard (D3) — P1-6

- [x] `route_after_root_eval` routes `ask` to `FINALIZE` before the dispatch
      branch.
- [x] Test: an ask goal whose `root_eval_route == "dispatch"` still finalizes.

## T3 — Read-only goals skip the wired-subagent edge (D4) — P1-5

- [x] `route_after_enter` sends `plan` / `ask` to `DISPATCH` regardless of
      `intent_route`.
- [x] Tests: plan + wired_subagent reaches `PLAN_REVIEW`; ask + wired_subagent
      finalizes.

## T4 — Hot-swap refused on read-only goals (D5) — P1-4

- [x] `SootheRunner.set_clarification_mode` returns `False` (no graph swap) when
      the live goal mode is `plan` / `ask`.
- [x] `StrangeLoop.set_clarification_mode` returns `False` and leaves
      `ctx.interaction_mode` untouched.
- [x] Tests for both layers.

## T5 — Sticky durable park rows (D6) — P1-1, P2 crash window

- [x] `loop_input_store`: park-id aware payload filter (`_payload_follow_on_park_id`
      + `_park_row_ids`) and, for both backends,
      `delete_parked_follow_on_by_id(loop_id, follow_on_id)` and
      `delete_other_parked_follow_on(loop_id, keep_follow_on_id)` next to the
      existing all-rows `delete_parked_follow_on(loop_id)`.
- [x] `loop_dispatcher`: worker does not delete `follow_on_park` rows at pickup;
      passthroughs for both new methods (best effort + `_durable_pending`).
- [x] `handlers`: confirm/dismiss delete their handoff's rows; void always
      deletes all park rows (even with an empty registry); new park deletes rows
      with a different id (D9) and logs.
- [x] Tests: row survives pickup, restart-replay rebuilds the registry, void
      with empty registry, replacement, rejected confirm keeps its row.

## T6 — `FollowOn.interaction_mode` removed (D7) — P1-2, P2

- [x] Delete the field from `sloop/state/schemas.py`; drop the kwarg in all three
      producers (`plan_mode_review`, `finalize` answered + ask).
- [x] Remove the dead `scratch.follow_on` leg in `finalize`'s producer chain.
- [x] Update schema/producer tests.

## T7 — Parked CE goal suppresses `follow_on` (D8) — P1-8

- [x] `_finalize_plan_mode_approve` checks the CE park state and emits
      `completed` without `follow_on` while parked.
- [x] Test: parked CE goal → no `follow_on` on the wire event (and no
      `finalize_goal`, no `goal_completion` ledger pair).

## T8 — Attach label follows `as_mode` (D10) — P1-3

- [x] `mode_followup_bar._apply_mode` passes `as_mode` to
      `attach_confirmed_follow_on_turn`.
- [x] `_send_to_agent` accepts an interaction-mode override used only for the
      attach-only label.
- [x] Test: "Draft a plan" confirm attaches with a plan label while the composer
      stays on `auto`.

## T9 — Dead code (P2)

- [x] Remove `STANDALONE_WORKING_MODES` from `composer_mode.py`.

## T10 — Verification

- [x] Targeted pytest for sloop / daemon / cli suites touched here.
- [x] `ruff check` + `ruff format` on changed files.
- [x] CHANGELOG entry (Unreleased → Fixed).

---

## Verification results (2026-12-12)

| Suite | Result |
|-------|--------|
| `packages/soothe` unit | 3654 passed, 16 skipped |
| `packages/soothe-daemon` unit | 1585 passed, 4 skipped |
| `packages/soothe-cli` unit | 1863 passed, 1 skipped |
| `ruff format --check` + `ruff check` (three packages) | clean |

## Implementation notes

- Keep `route_after_root_eval`'s ordering: fatal → plan → ask → dispatch →
  finalize.
- `enter_loop` remains the only writer of the channel; resume paths only *read*
  it and mirror onto the context.
- Park rows stay in `loop_input_queue`; `delete_loop` (loop GC) still removes
  everything.
- The persisted-mode read uses a sentinel (`_NO_PERSISTED_MODE`) so "no channel"
  (legacy checkpoint) and the valid agent value `None` stay distinguishable.
- Park deletion in `handlers` is addressed by handoff id: consume paths delete
  only their own rows, a replacement park deletes every *other* park row, and
  `_void_parked_follow_on` keeps the all-rows delete.
