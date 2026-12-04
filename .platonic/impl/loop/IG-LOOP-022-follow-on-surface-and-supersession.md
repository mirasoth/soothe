# IG-LOOP-022: Follow-On Surface Mode-Faithfulness, Continuation Seeding, and Supersession

**Status**: Implemented (2026-12-04) — T1–T7 landed; all three package suites
green (`soothe` 3435, `soothe-daemon` 1592, `soothe-cli` 1737), ruff clean.
**Origin**: Loop `01a23e61-6e40-7333-b708-3c51033e6f79` ("6f79", 2026-12-04, veya
workspace) plus the same-day TUI focus diagnosis. Two client-side defects found in
that session were fixed first (see "Landed context"); this IG covers the
remaining mechanism defects.

## Context

Incident (loop 6f79): the operator ran `/skill:platonic-coding discuss …` (a
multi-gate brainstorm flow). The skill asked one clarifying question; the goal
parked; the operator answered; the loop resumed the same goal, the step LLM
concluded after one Q&A instead of walking the skill's gate sequence, and the goal
finalized. `_answered_follow_on` minted a user-confirmed handoff whose
`goal_prompt` was the **bare answer** ("Rust→WASM web UI"); the daemon parked it
(`fol_b101f1a7e5cc`) and the TUI mounted the follow-up bar. The bar was unusable
via keyboard (focus defect — fixed); after 20 minutes the operator typed "go"
instead, which superseded the handoff — but nothing invalidated the parked
handoff, so it still sits in the daemon's durable registry and re-surfaces the
bar on every resume of that loop.

Evidence chain (`~/.soothe/data/loops/01a23e61-…/runner.log`, `~/.soothe/logs/{daemon,cli}.log`):

| # | Event | Evidence |
|---|-------|----------|
| 1 | Skill asked one question; goal parked | `08:10:26.917 ask_user gate confident — proposing veritas answer (kind=auto_confirm); routing to human`; `08:10:27.076 Committed goal boundary … status=awaiting_clarification` |
| 2 | Answer arrived as ordinary input; routed back into the **same** goal | `08:13:56.777 Queueing input …: Rust→WASM web UI`; `08:13:56.79 clarification resume reused CE goal 0ee13379`; SYR-01 replayed `mode=mid_goal` |
| 3 | Step LLM concluded after one Q&A (skill's gate sequence not followed) | `08:14:07.547 Step SYR-01 completed` — terminal output is the ask_user result echo (`User answered: Q…A…`) |
| 4 | Single-leaf DAG finalized (mechanically correct) | `08:14:15.928 [root_eval] eval skip predicate matched; finalize`; `08:14:16.034 Goal completed … action=ledger_direct` |
| 5 | Handoff minted from the **bare answer**; parked; boundary `handed_off` | `08:14:16.081 [Query] parked follow-on handoff … follow_on=fol_b101f1a7e5cc`; `08:14:16.236 Committed goal boundary … status=handed_off` |
| 6 | Bar mounted with plan-first default in an agent-mode session | `08:14:16.489 Unknown widget type ModeFollowUpBar` (mount; store junk — fixed); bar `_highlighted=0` → "Draft a plan" |
| 7 | Operator superseded the bar with manual input; parked handoff never invalidated | `08:34:45.139 Queueing input …: go`; no `follow_on_dismiss`/void anywhere — `fol_b101f1a7e5cc` remains parked |

### Landed context (prior session, uncommitted working tree)

- **F1 (focus routing)**: the bar never received keyboard focus (IG-CLNT-005
  forbids transcript cards self-focusing; no mounting surface claimed focus, so
  ↑/↓/Enter/Esc were dead). Fixed: mount sites call
  `ModeFollowUpBar.claim_keyboard_focus()` — APPROVAL_HEAD coordinator claim +
  converging request, released before the post-decision chat-input refocus.
  Covers the turn-end mount (`textual_adapter.py:5271`) and the resume mount
  (`_messages_mixin.py:258`).
- **F2 (transient persistence)**: the bar was serialized into the message store
  as an "[Unknown widget: ModeFollowUpBar]" APP entry that re-hydrated as junk.
  Fixed: `transient_card` class flag; `_mount_message` skips the store append.

## Defects

| # | Defect | Anchor |
|---|--------|--------|
| D1 | **Mode-blind surface**: the bar's option set and default are static — "Draft a plan" is first and highlighted, so Enter on an agent-origin handoff flips a normal agent session into plan mode. The handoff's own `interaction_mode` is `"agent"` for both producers; the ask-ladder default was reused mode-agnostically. | `mode_followup_bar.py:51-64` (`_OPTIONS`, `_highlighted=0`) |
| D2 | **Weak continuation prompt**: `_answered_follow_on` mints `goal_prompt` from the bare answers. Unlike its sibling mechanisms (plan approve seeds goal text + plan path; the IG-LOOP-021 orphan conversion seeds origin goal + Q&A), the continuation is not self-contained — "Rust→WASM web UI" alone is not a meaningful goal. This is the root of "the options feel wrong". | `finalize.py:612-642` |
| D3 | **Supersession leak**: only `follow_on_confirm` / `follow_on_dismiss` clear the parked registry. An organic user input that starts a new turn (the "go" in 6f79) leaves the stale park in place — the bar re-surfaces on every resume with a continuation the operator already replaced. | `soothe_daemon/server/handlers.py:109-152`; nothing in `_process_loop_input_message`'s input branch touches `_pending_follow_ons` |
| D4 | **Misleading resume-turn step title**: the step card reads "Execute user goal: Rust→WASM web UI" on clarification-resume turns — the title composes from the *turn's* input (the answer), while the executed task is the original goal. Reinforces the "the answer became a new goal" misreading. | `soothe/runner/_runner_strange_loop.py:755,766` (`step_title_with_goal(desc, user_input)`) |

Documented gap (non-goal, D5): the card-replay attach path sets
`_goal_completion_mounted_this_turn` but never `_pending_follow_on`; the two
authoritative surfaces for the bar are the live `completed` wire event and the
`fetch_loop_history` payload's `pending_follow_on` (attach performs a history
load), so this path is covered in practice.

## Design

Three invariants, four mechanisms. All reuse the unified follow-on guard line
(one daemon consumer, consume-once idempotency, persist-before-surface); nothing
below changes the park/confirm contracts.

### Invariants

- **INV-1 (mode-faithful default)**: the bar's highlighted default matches the
  **producing** goal's interaction mode — an agent-origin handoff never defaults
  to a plan-mode transition.
- **INV-2 (self-contained continuation)**: every user-confirmed handoff's
  `goal_prompt` carries the origin goal text plus the Q&A context — the same
  contract as plan approve (goal + plan path) and the orphan conversion
  (goal + Q&A block).
- **INV-3 (supersession)**: any organic user input that starts a new turn voids
  the loop's parked (unconfirmed) handoff. A superseded handoff never
  re-surfaces.

### M1 — `origin_mode` on the wire; mode-faithful bar default (fixes D1)

- `FollowOn` gains an additive `origin_mode: Literal["agent", "plan", "ask"]`
  field — the interaction mode of the **producing** goal (distinct from the
  existing `interaction_mode`, which is the continuation turn's mode).
  Producers mint it: `_answered_follow_on` → the goal's mode
  (`graph_state["interaction_mode"]`, available at the `node_goal_completion`
  call site); the ask producer → `"ask"`; plan approve → `"plan"` (informational
  — auto handoffs never mount the bar). The field flows untouched through the
  relay serialization, daemon park registry, and client dict.
- CLI: the bar seeds its initial highlight (and row order) from
  `follow_on["origin_mode"]`:
  - `"agent"` → "Execute in agent mode" first and highlighted (Enter applies
    it); "Draft a plan" demoted to the secondary option;
  - `"ask"` → today's order (plan first) — the ask→plan→execute ladder;
  - missing/unknown → plan first (byte-identical to today for old parks).
- Focus routing (F1) already landed, so the highlighted default is what Enter
  applies — INV-1 becomes user-visible exactly where it matters.

### M2 — Continuation seeding for answered clarifications (fixes D2)

`_answered_follow_on` builds `goal_prompt` as: origin goal text
(`resolve_user_request(state)` — same source the ask producer uses) + the
IG-LOOP-021 M2 Q&A block format, one block per answer:

```
<origin goal text>

Clarification answered by operator:
Q: <question>
A: <answer>
```

The stash already carries the Q&A pairs (`clarification_handoff_answer`); the
origin text is read at the mint site. This aligns the two sibling mechanisms
(answered-clarification mint and orphan conversion) on one seeding contract, and
makes both bar options semantically complete: "Execute" runs the original
request with the answer embedded; "Draft a plan" plans it.

### M3 — Supersession invalidation (fixes D3)

- Daemon (authority): when `_process_loop_input_message` starts a turn from an
  **organic** input — `type == "input"` with neither `_follow_on_id` nor
  `_auto_enqueued_exec` (follow-on confirms and `fol_clar_*` conversions are
  enqueue-originated, not organic) — it voids the loop's parked handoff
  (`_pending_follow_ons.pop`) with an INFO log before the turn runs. The
  registry is daemon-durable and restart-replayed, so the daemon is the only
  place the void is authoritative.
- Client (cosmetic): submitting a chat input while a `ModeFollowUpBar` is
  mounted removes the bar (the operator typed instead of confirming). No wire
  signal is sent — the daemon-side void in the same submit already cleared the
  park; a late confirm against a voided park degrades to today's graceful
  "handoff unavailable" notify.
- Persist-before-surface is preserved: voiding happens at turn start, before
  any new boundary/park could re-surface.

### M4 — Resume-turn step title shows the original goal (fixes D4)

On clarification-resume turns, the step-card title must compose from the
restored CE goal text, not the turn's input. The resume path already restores
the original goal ("restoring original goal from CE"); the runner threads that
text into the step-title composition for `step_title_with_goal` on resume turns
(display only — the EXECUTION TASK and goal tree already use the original goal).

### Decision record

| Question | Options | Choice |
|---|---|---|
| Default-seeding source (M1) | (a) wire field `origin_mode`; (b) client-side turn mode | (a) Authoritative for the live mount, the resume mount, and parks replayed after a daemon restart; the client-side turn mode is unavailable on the resume path. Additive field — no client package change needed. |
| "Draft a plan" for agent-origin | (a) hide; (b) demote to secondary | (b) Recommended: once M2 makes the prompt self-contained, a plan-mode continuation is a legitimate cautious choice for large work; the 6f79 surprise came from the *default*, not the presence. (a) is a one-line reviewer override if a strict agent-only surface is preferred. |
| Supersession enforcement (M3) | (a) daemon turn-start void; (b) client dismiss signal | (a) The daemon owns the durable park registry; a client-only dismiss leaves the stale park replaying after restarts. Client removal stays cosmetic. |
| Seeding format (M2) | (a) new format; (b) reuse the fol_clar block | (b) One contract across both sibling mechanisms; consumers (veritas, decompose) already read goal text. |

## Task Plan

| # | Task | Files (anchors) | Status |
|---|------|-----------------|--------|
| T1 | `FollowOn.origin_mode` field; all three producers mint it | `sloop/state/schemas.py:292`; `sloop/stations/completion/finalize.py:612` (threads `graph_state["interaction_mode"]`), `:944`; `sloop/plans/plan_mode_review.py:339` | Done |
| T2 | `_answered_follow_on` seeds origin goal + Q&A block | `finalize.py:612-660` | Done |
| T3 | Bar mode-faithful order/default from `origin_mode` | `soothe_cli/tui/widgets/messages/mode_followup_bar.py` (`_rows` seeded in `__init__`; position-based compose/highlight/click/apply) | Done |
| T4 | Daemon supersession void + client bar removal on organic submit | `soothe-daemon/src/soothe_daemon/server/handlers.py` (`_void_parked_follow_on` + organic-input check before `run_query`); `soothe_cli` `_handle_user_message` → `_remove_mounted_follow_up_bars` | Done |
| T5 | Resume-turn step title uses the restored goal text | `sloop/strange_loop.py` (`goal_restored` emit on clarification resume); `soothe/runner/_runner_strange_loop.py` (`title_goal_text`) | Done |
| T6 | Tests (see strategy) | soothe 9 new/updated; soothe-daemon 5 new; soothe-cli 6 new | Done |
| T7 | CHANGELOG + design-doc sync | `CHANGELOG.md`; this doc; unified follow-on draft | Done |

## Testing Strategy

- **soothe**: `FollowOn` schema/producers — ask completion mints
  `origin_mode="ask"`; answered-clarification mint carries the goal's mode;
  plan approve carries `"plan"`. `_answered_follow_on` prompt contains origin
  text + one Q&A block per answer; empty-answer stash still mints nothing.
  Resume-turn title composes from the restored goal (unit on the title
  composition with a resume-context fixture).
- **soothe-daemon**: organic input with a parked handoff → registry emptied,
  INFO log, history payload no longer carries `pending_follow_on`;
  `follow_on_confirm` enqueue and `fol_clar_*` conversion inputs do **not**
  void (they consume or are enqueue-originated); dismiss/confirm idempotency
  unchanged.
- **soothe-cli**: bar default per `origin_mode` — `"agent"` → exec row first
  and highlighted, Enter applies agent confirm; `"ask"` → plan first; missing →
  plan first (legacy parks). Organic chat submit with a mounted bar removes it
  and sends no dismiss signal. F1/F2 regression tests stay green.
- **Repro-first**: a fixture replaying the 6f79 shape (answer consumed →
  finalize → park → organic "go") must show the stale park voided after T4 and
  a seeded prompt after T2.

## Non-Goals

- **Skill-LLM compliance (the Q1 root cause)**: the machinery already supports
  iterative Q&A — every `ask_user` parks and resumes the same goal; the early
  conclusion was the step LLM's decision against the skill's gate sequence
  (`references/brainstorm/brainstorm.md:33-38`), a prompting/skill matter
  outside this repo. No loop mechanism will force continuation after an answer.
- **D5 card-replay attach surfacing**: the live `completed` event and the
  history payload are the two surfaces; attach performs a history load.
- No change to `confirmation="user"` park semantics, consume-once idempotency,
  boundary `handed_off` vocabulary, or the plan-approve auto handoff.
- No client `MessageType` additions and no bar redesign beyond order/default.
- No retroactive repair of 6f79's stale parked row (superseded by this session's
  later goals; a future manual `loop_follow_on` dismiss can clear it).

## References

- Incident data: `~/.soothe/data/loops/01a23e61-6e40-7333-b708-3c51033e6f79/runner.log`,
  `~/.soothe/logs/{soothe,daemon,cli}.log` (2026-12-04 08:09–08:35)
- `.platonic/drafts/2026-11-30-unified-goal-follow-on-design.md` (unified
  follow-on contract; slices 1–5)
- `.platonic/impl/loop/IG-LOOP-021-clarification-park-integrity.md` (M2 Q&A
  seeding contract this design mirrors; park gate)
- RFC-LOOP-023 §13a (park-integrity normative spec)
- CHANGELOG.md — follow-on entries (unified handoff; answered-clarification
  no-stale-park fix)
