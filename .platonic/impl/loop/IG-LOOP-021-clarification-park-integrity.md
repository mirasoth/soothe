# IG-LOOP-021: Clarification Park Integrity and Orphaned-Answer Continuation

**Status**: Implemented (2026-11-30) — T1–T7 landed; `verify_finally` green.

## Context

Incident (loop `01a22b19-7ec5-7972-8416-93fd2017bf99` "bf99", 2026-11-30, xpark-lab-page
workspace): the operator answered a two-question `ask_user` card ("video range →
show 2–3 samples", "release → local build"). The next turn re-asked the same
tradeoff ("deploy all 60 videos?") and planned work that contradicted the answer
("Extract all 60 play_urls and download remaining videos"). Evidence chain from
`~/.soothe/data/loops/01a22b19-…/runner.log`, `display.db`, `context.db`:

| # | Event | Evidence |
|---|-------|----------|
| 1 | First `ask_user` deferred to the human; goal parked | `14:38:38 save goal: …_goal_0 status=awaiting_clarification` |
| 2 | Coverage-eval clarification auto-answered by veritas and the goal completed underneath the parked ask | `14:39:30 veritas result defer=False answers=1 origin=coverage_gate rationale=…按全部本地化执行…`; CE goal `560a8748` persisted `status=completed` in `context.db` |
| 3 | Turn terminal committed a `completed` boundary while the ask card was still pending in the UI | `14:40:20 Committed goal boundary … status=completed`; worker released |
| 4 | Operator answer arrived; both resume mechanisms failed | `14:56:26 clarification resume … found no active CE goal … creating a new CE goal from restored state`; `Created goal 22407171: ""` (empty description); runner: `clarification_answer flag set but no pending clarification in state … falling back to normal invocation` |
| 5 | Continuation goal ran with empty context | veritas on the next ask: `原请求与目标均为空`, `context_steps=0`; step todos contradicted the answer (download all 60) |
| 6 | Same question re-asked | `15:19:25 ask_user(KZZ_01…) → defer=True` — the redundant card |

Root cause is structural, not incidental: a human-deferred clarification parked
**mid-execute** is not turn-terminal the way plan-mode review is — the wave's
sibling steps, the coverage eval, and the completion stations keep running and
may complete the goal underneath the park. The answer then has nothing to
resume into, and the fallback path (`strange_loop.py:799`) creates a fresh CE
goal with an **empty description**, projecting neither the original request nor
the Q&A pair. The control comparison inside the same loop is the second ask
(15:16): it parked turn-terminally, the CE goal stayed `awaiting_clarification`,
and its resume at 15:18:57 correctly reused `CE goal 22407171` — the shared
relay path works when the park holds.

Plan-mode review is immune for three reasons this design generalizes:
(1) its park is the turn terminal in the planning phase — no coverage/completion
station runs after it; (2) approve never resumes in place — it mints a
`FollowOn` continuation seeded with the original goal text + plan path
(`plan_mode_review.py:328-348`); (3) its payload is dual-persisted
(relay_state + disk artifact) with a disk fallback hydrate.

## Design

Three invariants, four mechanisms, one guard line reused.

### Invariants

- **INV-1 (park precedence)**: while a goal holds an unanswered,
  human-deferred clarification, the goal must not be completed. The turn parks
  with boundary `status="awaiting_clarification"` and the CE goal stays
  `awaiting_clarification`.
- **INV-2 (no empty-context answer)**: a clarification answer never degrades
  to an empty-context goal. Two legal paths — in-place resume (pending
  present; unchanged) or follow-on continuation (goal already terminal): the
  continuation goal is seeded with the origin goal text and the Q&A pair.
- **INV-3 (loud consistency)**: completing a goal (boundary commit or CE
  mutation) while the sloop goal status is `awaiting_clarification` is a loud
  refusal, never a silent overwrite.

### M1 — Completion park gate (upstream; enforces INV-1)

- The finalize/completion station and the boundary-commit caller
  (`loop_card_manager.commit_goal_boundary`, `loop_card_manager.py:602`) check
  the park before committing `status="completed"`: if the sloop goal record is
  `awaiting_clarification` or the relay inbox holds a parked human-bound head,
  commit the boundary with `status="awaiting_clarification"` instead and leave
  the CE goal parked.
- Veritas arbitration (`clarification/auto.py`) never un-parks a goal it did
  not park: a `coverage_gate`/`execute` answer resolves its own request only;
  the completion gate above is the enforcement point, not the answer path.
- The relay inbox remains the serialization point — later clarifications queue
  behind the parked head.

### M2 — Orphaned-answer follow-on continuation (downstream; enforces INV-2)

Daemon-side conversion at the single follow-on consumer line
(`soothe_daemon/query/engine.py`, the branch consuming `follow_on` from
`STRANGE_LOOP_COMPLETED`):

- When a clarification-answer input arrives and the loop's goal record is
  **not** `awaiting_clarification` (nothing parked — the goal already
  completed, as in bf99 step 4), the daemon converts the answer into a
  continuation goal through the same enqueue branch:
  - `goal_prompt` = origin goal text (from the last goal boundary /
    `display.db`) + an embedded Q&A block
    (`Clarification answered by operator: Q: … A: …`) — the continuation is
    self-contained, mirroring how plan approve embeds the plan path;
  - `_follow_on_id = fol_clar_<answer-hash>` for consume-once idempotency;
  - boundary lineage: the continuation turn's boundary records `follow_on_id`
    linking to the origin goal (folding keeps one lineage — same contract as
    slices 2–4 of the unified follow-on design).
- The daemon-side conversion is authoritative; the runner-side fallback
  (`orchestrator/runner.py:206-211`, `snapshot_has_unanswered_pending` False)
  becomes a defense-in-depth loud warning: if it still sees an orphaned answer
  (unreachable after M2), it logs at ERROR and proceeds with today's normal
  invocation.

### M3 — CE goal creation fallback must seed (defense in depth)

`strange_loop.py:799-806` (create CE goal when no resumable goal exists):
the description is `resolve_planning_goal(state) or execution_goal or
<restored goal-record text>`; an empty description is a loud warning plus the
goal-record fallback — never a silent empty goal. Also fixes the second resume
in bf99 (`reused CE goal 22407171: (empty)`).

### M4 — Boundary status vocabulary: `awaiting_clarification`

- `build_goal_boundary_mutation` / `commit_goal_boundary` accept
  `status="awaiting_clarification"` (additive, alongside `completed` /
  `handed_off`).
- `fetch_loop_history` segment folding and `repair_goal_segment_cards` treat
  it as segment-terminal like `completed`; the segment tail surfaces the
  pending question card so a reconnecting client re-renders the ask.
- The subsequent answer turn folds under the same segment via `follow_on_id`
  lineage (M2), so the Q&A renders inside one goal segment instead of
  starting a new one.

### Decision record

| Question | Options | Choice |
|---|---|---|
| Where to stop the race | (a) gate every station that can complete a goal; (b) make the parked clarification turn-terminal for the whole wave | (a) One gate at the completion/boundary commit — sibling steps keep finishing (their work is not wasted), only the terminal transition is held |
| Orphaned answer handling | (a) inject the answer into the completed goal's thread; (b) follow-on continuation goal seeded with Q&A | (b) The completed root cannot legally resume (cf. plan-mode Bug #3); the follow-on branch already exists with the right guards (consume-once, turn-gated) |
| Q&A persistence | (a) CE ledger pair rows; (b) embedded in the continuation goal text | (b) The consumers that failed in bf99 (veritas, decompose) read the goal description; embedding is the same contract as plan approve. Ledger rows are a non-goal |
| Park detection authority | (a) graph snapshot pending check; (b) sloop goal record status | (b) The snapshot pending is volatile (consumed by the racing path — that is the bug); the goal record + relay inbox head is the durable source of truth (RFC-LOOP-023 §7.6 already declares it) |

## Task Plan

| # | Task | Files (anchors) | Status |
|---|------|-----------------|--------|
| T1 | Boundary park gate: refuse `completed` when parked; commit `awaiting_clarification` boundary | `soothe-daemon/src/soothe_daemon/query/engine.py` (stream capture + boundary status); `display/loop_card_manager.py` (status passthrough) | Done |
| T2 | CE-side gate + sloop finalize gate: terminal transitions hold while parked | `sloop/stations/completion/finalize.py` (`_finalize_ce_goal_if_unparked`, both call sites); `sloop/state/sloop_manager.py` (`finalize_goal` guard) | Done |
| T3 | Boundary status vocabulary + folding + repair | `build_goal_boundary_mutation` (no status validation — additive), `fetch_loop_history` passthrough, `repair_goal_segment_cards` keeps non-completed segments as-is | Done |
| T4 | Daemon orphan conversion: answer input + goal not parked → follow-on enqueue with seeded `goal_prompt` + `fol_clar_*` id | `soothe-daemon/src/soothe_daemon/server/handlers.py` (`_convert_orphan_clarification_answer` + run_query call site) | Done |
| T5 | Runner orphan loud fallback | `sloop/orchestrator/runner.py` (ERROR-level orphan log, behavior unchanged) | Done |
| T6 | CE goal fallback seed | `sloop/strange_loop.py` (`_latest_prior_goal_description` + seed chain + loud empty log) | Done |
| T7 | Park-integrity + orphan-conversion tests | `soothe/tests/unit/core/loop/core/test_park_integrity.py` (14), `soothe-daemon/tests/unit/server/test_clar_orphan_conversion.py` (8), `test_loop_card_manager.py` parked-boundary test | Done |
| T8 | Spec sync: RFC-LOOP-023 §13a, unified follow-on draft slice 5, rfc-history | `.platonic/specs/loop/RFC-LOOP-023-…md`, `.platonic/drafts/2026-11-30-unified-goal-follow-on-design.md` | Done |

## Implementation Notes (2026-11-30)

- The bf99 first-ask sequence is now fully explained: the coverage-gate
  clarification was **auto-answered by veritas** (defer=False, "全部本地化")
  while the sloop goal record stayed parked, and finalize completed the CE
  goal underneath it; the operator then answered a stale card. Two fixes
  target exactly that: the park-status hygiene (an answered request clears
  the sloop park via `mark_goal_clarification_resolved`) and the daemon-side
  orphan conversion (stale-card answers become seeded continuations).
- The engine-side boundary park signal is event-captured per turn:
  `clarification_deferred` is sticky; `clarification_requested` sets
  in-flight and `clarification_answered` clears it. After a hard defer the
  graph interrupts (nothing else runs in the turn), so the flags cannot be
  wrongly cleared in-turn. A turn that ends with an unanswered request
  (manual-mode interrupt park included) commits `awaiting_clarification`.
- The orphan conversion reads the **last goal boundary status** (the
  daemon-owned durable store) as the park signal — not the graph snapshot's
  pending flag, which is exactly what the racing path consumed in bf99.
  Duplicate submissions are dropped by scanning committed boundaries for a
  matching `fol_clar_*` lineage id (the continuation turn's boundary records
  the handoff id).
- Not covered by automated tests (accepted gap): a full-graph repro fixture
  replaying the exact bf99 interleaving (park → coverage auto-answer →
  finalize → stale answer). Each gate is unit-covered instead; the
  integration shape matches the second-ask park in bf99, which already
  works end-to-end in production.

## Testing Strategy

- **Repro-first**: a fixture reproducing the bf99 ordering (park at 14:38 →
  coverage auto-answer → completion at turn terminal → answer at +16 min)
  must fail before T1/T4 and pass after.
- Park gate unit tests: completion attempted while parked → boundary
  `awaiting_clarification`, CE goal stays parked; not-parked completions
  byte-identical to today.
- Daemon orphan tests: answer for a parked goal → in-place resume (unchanged);
  answer for a completed goal → one continuation goal (idempotent on replay),
  goal_prompt contains origin text + Q&A; duplicate answer input → single goal.
- Folding tests: `awaiting_clarification` terminates a segment and surfaces
  the question card; the continuation folds under `follow_on_id`.
- Runner fallback test: orphan answer at runner level → ERROR log, normal
  invocation proceeds (defense in depth only).
- CE seed test: fallback creation with empty planning goal → description
  seeded from the goal record, warning logged.

## Non-Goals

- No change to the relay channel, clarification protocol, veritas prompts, or
  the structured ask widget — the shared path works when the park holds.
- No CE ledger Q&A pair rows (embedded in the continuation goal text instead).
- No retroactive repair of already-broken loops (bf99's data stays as-is).
- No new client surface: the existing pending-card render is the ask surface;
  the continuation turn renders as a normal goal turn.

## References

- RFC-LOOP-023 §13a (this design's normative spec)
- `.platonic/drafts/2026-11-30-unified-goal-follow-on-design.md` (follow-on
  guard line this design reuses; slice 5)
- Incident data: `~/.soothe/data/loops/01a22b19-7ec5-7972-8416-93fd2017bf99/runner.log`,
  `~/.soothe/data/databases/{display,context}.db`
