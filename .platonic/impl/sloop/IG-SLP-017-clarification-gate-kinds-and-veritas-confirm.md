# IG-SLP-017: Clarification gate kinds and the veritas confirm window

## Context

Incident (loop `01a2352c-fe08…`, 2026-11-30): the TUI showed
`Clarification (1 pending) — Awaiting your answer` for a coverage-gate
question ("Bridge scope") while the loop kept executing. `runner.log`:

| Time | Event |
|------|-------|
| 13:19:14 | eval queued a user-decision gate → `clarification_requested` (mode `manual`) → TUI mounted the card |
| 13:19:48 | veritas started |
| 13:20:12 | `defer=False confidence=0.80 answers=1` → the answer applied, the goal was resolved, iteration 1 continued |
| 13:20:28 | reconcile committed HNT-01/HNT-02 and HNT-01 ran while the card still read `Awaiting your answer · 0/1` |

Three structural defects behind the symptom:

| # | Defect |
|---|--------|
| 1 | **Two independent veritas judgment paths.** `AskUserGateMiddleware` answers confident `ask_user` calls inline (synthetic `ToolMessage`, zero interrupts) with its own private `_classify`; `AutoClarificationPolicy` has a second copy of `_classify` for the station path. The inline path never surfaces the answer to the human at all. |
| 2 | **Gate classification lives in three places with different rules.** `auto.py` routes by `_HUMAN_GATE_ORIGINS`, `await_user._mode_for_policy` re-derives the emit mode from the same set plus a literal `"tool_approval"`, and `execute.py`'s early emit hard-codes `mode: "manual"` — which is why the card says "Awaiting your answer" for a request veritas is about to answer. |
| 3 | **A direction choice is arbitrated by veritas at 0.4 confidence.** `coverage_gate` questions are, by construction, "the goal is blocked on a user decision" (`origins.py`), yet veritas answers them like any `ask_user`. The human only learns of the decision after the loop has moved on. |

## Design

### 1 — One gate classifier

New module `sloop/clarification/gate_kinds.py`:

```python
GateKind = Literal["human", "auto_confirm", "auto"]

def classify_gate(origin: str, *, human_attached: bool) -> GateKind
```

| Gate | Members | Behavior with a human attached | Behavior without a human |
|------|---------|-------------------------------|--------------------------|
| `human` | `plan_mode_review`, `rail_pause`, **`coverage_gate`**; `tool_approval` without a human | parks on the interactive relay; veritas is never consulted | unchanged ladder (autopilot retry when opted in, else hard defer → the goal parks until a human connects) |
| `auto_confirm` | `execute` (ask_user), **`tool_approval`** | veritas answers; the answer is *proposed* through the same interactive park with a confirm window | veritas answer applies immediately — **except** tool approval, which is `human` here: a grant is never made by veritas alone |
| `auto_confirm` | every other origin (`execute`) | veritas answers; the answer is **proposed** to the human through the same interactive park with a confirm window | — |
| `auto` | every other origin | — | veritas answer applies immediately (nobody can confirm) |

`coverage_gate` is the structural definition of a "direction choice": the eval
already determined the goal is blocked on a user decision. `ask_user`
questions are **not** classified by their options on purpose — every
`QuestionSpec` carries 2–4 options, so "has options" cannot separate a
direction choice from a routine clarification, and a keyword reading of the
question text is banned (AGENTS rule 9).

The same module owns `classify_veritas_result(result, *, min_confidence)`,
the single confidence/defer classification consumed by both the middleware
and the station policy. `auto_min_confidence` defaults to **0.65** (was 0.4).

### Tool approval on the auto_confirm path

`tool_approval` takes the same path as `ask_user` when a human is attached:
the station runs veritas (including its decision fast path), maps the
decision token onto the card's option label
(`gate_kinds.tool_approval_proposal_labels`, reusing the outbox's decision
vocabulary so `approve`/`deny` land on `Approve`/`Reject`), and parks on the
interactive relay with the proposal. The card preselects the label and counts
down exactly like an ask_user proposal.

Guards:

- A token outside the decision vocabulary, or with no matching option, is
  not proposed — the request stays a plain human gate instead of failing
  safe to a silent reject.
- With the confirm window disabled (`auto_confirm_timeout_s: 0`) a tool
  approval with a human attached is still a plain human gate; only
  `ask_user` answers apply immediately in that configuration.
- Without a human attached `tool_approval` is a `human` gate (retry
  sentinel or park): veritas never grants a tool call on its own.
- A loop allowlist grant (`execute.py`) is still minted only for
  `source == "human"` answers, so a veritas-confirmed approval does not
  generalize to later calls of the same tool.
- The ACP channel keeps routing tool approval through the permission
  bridge (`session/request_permission`), which has no confirm window; the
  loop parks until the client answers that request.

### 2 — One park path for every human-visible gate

`classify_gate` is the only branch. Everything a human sees goes through
`InteractiveClarificationPolicy._answer` → `interrupt()`; the only difference
between `human` and `auto_confirm` is that the latter's payload carries a
proposed answer:

```
clarification_requested {
  questions, origin_node, step_id,
  mode: "manual" | "auto_confirm",
  auto_answer: [..],            # auto_confirm only
  confidence: 0.80,             # auto_confirm only
  confirm_timeout_s: 10,        # auto_confirm only
}
```

- `AutoClarificationPolicy.answer()` — `human` → relay (unchanged);
  `auto_confirm` → veritas → on a confident result delegate to the fallback
  with `auto_answer=`; `auto` → veritas result returned directly.
- `AskUserGateMiddleware` — a confident result under `auto_confirm` becomes a
  `needs_confirm` outcome: it is bundled into the existing
  `gate_deferred` interrupt with `auto_answer` / `auto_confidence` instead of
  being answered inline. A bundle mixes confirmable and genuinely deferred
  outcomes → it is a plain human gate (no `auto_answer`). The detector copies
  the two fields onto the request metadata so they survive the relay
  checkpoint into the resume turn.
- `execute.py`'s early emit and `await_user.py`'s station emit both build
  their payload with `gate_kinds.build_requested_payload(policy, request)`.
  No caller derives the mode any more. A request whose proposal is already
  known announces `auto_confirm` right at capture; one veritas has not
  answered yet announces `manual` (so the card is mounted before the
  station's emit can race the park) and the policy re-announces it as
  `auto_confirm` (proposal) or `manual` (deferred) — the mounted card is
  upgraded in place, never duplicated.
- The interactive policy marks provenance on resume: answers equal to the
  proposed answer → `source="veritas"` with
  `audit.auto_answer_confirmed=True`; anything else → `source="human"` with
  `audit.overrode_auto_answer=True`.
- `clarification_answered` now carries `questions`, `answers`,
  `origin_node`, `step_id`, `gate` so a surface that still shows an
  un-submitted card can close it.

### 3 — Confirm window on the human surfaces

The host proposes; each human surface owns its countdown (it is the only
party that knows whether the human is looking). Window length is
`agent.clarification.auto_confirm_timeout_s` (default `10`, `0` disables the
window and applies the veritas answer immediately).

**TUI (`StructuredAskUserWidget`)** — `auto_confirm` mode:

- mounts with the veritas answer preselected (option match, or the custom row
  when the answer matches no option) and a countdown line
  `Veritas proposed (0.80) — applying in 9s · any edit takes over`;
- any take-over input stops the timer and the card becomes a plain human gate:
  option/question navigation, selecting a different option, editing the
  custom text;
- Enter / Submit on the untouched proposal confirms it early;
- expiry finalizes through the normal `Submitted` path (no second wire
  shape); if a resume turn is still in flight the card re-arms for one
  second instead of dropping the answer;
- Esc keeps its abandon semantics (empty answer → the station hard-defers,
  which is the human-gate park).

**ACP channel** — `elicitation/create` is sent as today; when the request
carries `auto_answer` the wait uses the confirm window instead of the
permission timeout and, on expiry, submits the veritas answer through the
same `submit_loop_input(clarification_answers=…)` path a human reply uses. A
client without form elicitation applies the proposal after the window.

### 4 — Config

| Key | Old | New |
|-----|-----|-----|
| `agent.clarification.auto_min_confidence` | `0.4` | `0.65` |
| `agent.clarification.auto_confirm_timeout_s` | — | `10.0` |

Both defaults are mirrored in the `AutoClarificationPolicy`,
`build_default_clarification_policy` and `AskUserGateMiddleware` signatures.

## Tasks

| # | Task | Files |
|---|------|-------|
| T1 | `gate_kinds.py`: `GateKind`, `HUMAN_GATE_ORIGINS`, `classify_gate`, `classify_veritas_result`, `build_requested_payload`, `auto_answer_from_metadata` | `sloop/clarification/gate_kinds.py` |
| T2 | `AutoClarificationPolicy`: classify once, confirm-window delegation, shared veritas classification | `clarification/auto.py` |
| T3 | `InteractiveClarificationPolicy`: `auto_answer` on the announce + interrupt payloads, provenance on resume | `clarification/interactive.py` |
| T4 | Station emit + answered-event enrichment through `gate_kinds` | `stations/sidecars/await_user.py` |
| T5 | Early emit through `gate_kinds` | `stations/execute/execute.py` |
| T6 | `needs_confirm` outcome + `auto_answer` on the deferred interrupt; shared classifier | `middleware/ask_user_gate.py`, `clarification/detector.py` |
| T7 | Config defaults + wiring | `config/models.py`, `clarification/runtime_factory.py`, `clarification/selector.py` |
| T8 | ACP confirm window | `soothe-daemon/channels/acp.py` |
| T9 | TUI confirm card (preselect, countdown, take-over, expiry) + adapter wiring | `tui/widgets/messages/structured_ask_user.py`, `tui/textual_adapter.py`, `tui/app/_execution.py` |
| T10 | Tests for T1–T9; CHANGELOG (soothe, soothe-cli, soothe-daemon) | `tests/`, `CHANGELOG.md` |

## Deliberate non-goals

- **No host-side timer for the WebSocket TUI.** The host cannot inject a
  turn into a parked loop without racing the surface's own submission, and a
  duplicate `clarification_answer` turn degrades to a bare goal. The loop
  stays parked until the surface submits; a reconnected TUI hydrates the
  pending card as a plain human gate, which is the safe direction.
- **No veritas suggestion on `human` gates.** Running veritas only to
  decorate a card costs a ~50 s round trip the human did not ask for.

## Verification

- `tests/unit/core/loop/clarification/test_gate_kinds.py` — classifier
  truth table, payload builder, veritas classification parity.
- `test_auto.py` — coverage gate is a human gate; confident veritas under a
  human delegates with the proposal; `auto_confirm_timeout_s=0` applies
  immediately.
- `test_interactive*.py` — announce/interrupt payloads; provenance on resume.
- `test_ask_user_gate.py` — confident + human → deferred interrupt with
  `auto_answer`; mixed bundle drops it; autopilot unchanged.
- `test_await_clarification.py`, execute early-emit tests — mode and
  `auto_answer` on both emits.
- CLI: `test_structured_ask_user_confirm.py` — preselect, countdown
  expiry → `Submitted`, take-over stops the timer, `_agent_running` re-arm.
- Daemon: ACP auto-confirm timeout submits the veritas answer.
- `./scripts/verify_finally.sh` green.
