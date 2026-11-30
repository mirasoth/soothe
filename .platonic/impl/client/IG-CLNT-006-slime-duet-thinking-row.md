# Implementation Guide: Slime Duet — Thinking Row Animation Story + Animation Clock

> Implementation guide for enriching the thinking-row slime animation (pink slime girl,
> encounter story) and consolidating TUI animation timers into a single app-level clock.
>
> **Crate/Module**: `soothe_cli/tui/widgets/slime.py`, `soothe_cli/tui/widgets/loading.py`,
> `soothe_cli/tui/anim_clock.py` (new), `soothe_cli/tui/widgets/messages/_helpers.py`,
> `soothe_cli/tui/widgets/messages/{cognition_step,assistant}.py`,
> `soothe_cli/tui/widgets/plan_quick_view_overlay.py`, `soothe_cli/display/theme.py`,
> `soothe_cli/tui/app/_ui.py`
> **Related IGs**: IG-CLNT-001..005 (thinking-row / bottom chrome context)
> **Language**: Python 3.11+ (Textual; no new dependencies)
> **Repos**: soothe monorepo, `packages/soothe-cli`

---

## 1. Overview

### 1.1 Purpose

The thinking row currently shows a single green pixel-slime hopping in the blank space
after the status hint (introduced with `tui/widgets/slime.py`). Two follow-ups were
approved by the user (2026-11-30):

1. **Design A — Slime duet**: add a pink slime girl; the two slimes wander, approach
   each other, meet with a heart, celebrate, and separate. Encounters bind to real loop
   events (phase-label changes), pauses seat the pair, and loop end dozes both onto the
   tip row where they stopped.
2. **Performance**: consolidate the four independent 0.2 s `set_interval` timers
   (loading, cognition step, assistant dot, plan quick-view overlay) into one app-level
   animation clock, memoize the loading row composition, and skip no-op repaints.

### 1.2 Decisions (user-approved)

| Decision | Choice |
|---|---|
| Design direction | A: dual-slime encounter story (rejected: token-tamagotchi, mini-runner, mirror duet) |
| Perf scope | All items in this change, including the app-level clock rewiring |
| Girl color | New `ThemeColors.companion` token (dark `LC_PINK`, light `LC_LIGHT_PINK`); no reuse of the error token |

### 1.3 Constraints

- Thinking row is a single text line; braille sprites encode 2×4 px per cell — every
  sprite stays 4 px tall (one text row) and the pair must fit the blank segment between
  the status hint and the row's right edge.
- The `SlimeState` snapshot handoff (loading row → tip row → next loop) keeps its
  contract: the hero slime dozes off where it stopped and wakes up at the same column.
- No persistence: the duet is session-scoped decoration (token-growth persistence was
  explicitly rejected).

---

## 2. Design

### 2.1 Sprites (`slime.py`)

New braille sprites authored as ASCII grids, converted at import time by the existing
`_braille_sprite` (zero runtime decode cost):

| Sprite | Grid | Meaning |
|---|---|---|
| `GIRL_RUN_FRAMES` | 8×4, twin bow dots on row 0 (`..#..#..` over the head) | girl stretch/squash hop |
| `GIRL_SLEEP_SPRITE` | 14×4, flattened with bow pixels + floating "z" | girl dozing on tip row |
| `HEART_SPRITE` | 6×4 heart | shown between the pair during MEET/CELEBRATE |

The girl's land frame equals the hero's (color carries identity when squashed); the
bow pixels appear only in the stretch and sleep poses.

### 2.2 Duet state machine (`slime.py`)

`SlimeDuet` owns two `SlimeRunner` actors (hero left half, girl right half) plus a
phase:

```
WANDER ──(encounter trigger)──▶ APPROACH ──┬─(70%)──▶ MEET ──▶ CELEBRATE ──┬─(75%)──▶ WANDER
        ▲                                  └─(30%)──▶ WANDER (near-miss)   └─(25%)──▶ EXIT ──▶ WANDER (absent) ──▶ ENTER ──▶ WANDER
        └──────── girl absent: hero roams the full row until she walks back in ◄────┘
```

- **WANDER**: each actor bounces inside its own half (hero `[min_x, mid]`, girl
  `[mid + heart_gap, max_x]`); while the girl is away the hero roams the full row.
- **Encounter triggers**: (a) explicit `request_encounter()` — called by the loading
  widget on `activate_status` (phase-label change = step boundary), ignored while not
  WANDER or within cooldown or the girl is away; (b) auto-trigger every
  `_AUTO_ENCOUNTER_TICKS` (≈8 s).
- **APPROACH**: both walk toward the precomputed meet anchor
  (`meet_x = center(row) - (2·sprite + heart)//2`) using normal hop frames.
  On arrival a `_PASS_BY_CHANCE` (30%) roll decides the outcome.
- **MEET** (2 ticks): both render land (squash) frames, `HEART_SPRITE` sits between.
- **CELEBRATE** (2 ticks): both render jump (stretch) frames, heart stays.
- **Near-miss** (30% of encounters): each slime walks clear across to the other
  side's anchor, brushing past the other at the center — no heart ever appears;
  the encounter cooldown still applies, and the pair **swaps wander halves** (the
  girl now roams the left half) until the next encounter crosses them back. The
  swap is why `DuetFrame` carries ordered `(role, segment)` actors instead of
  fixed hero/girl fields: which color sits on which side now depends on the swap.
- **EXIT** (25% roll after a celebration, also rolled once at duet start): the girl
  walks off the right edge and is absent for a random 20–60 ticks (4–12 s); she then
  walks back in (`ENTER`) from the edge to her wander half.
- **PAUSED** (widget-level): both render land frames side by side, no tick movement.
- Rows too narrow for the pair degrade to hero-only (`girl_segment is None`); too
  narrow even for the hero keeps the current hidden behavior.
- Randomness is funneled through module-level `_chance(p)` / `_absent_duration()`
  so tests can stub rolls deterministically.

`DuetFrame` (frozen dataclass) is the render unit: `slime_segment`, `heart_segment`,
`girl_segment` (each `None`-able pad+sprite strings, in left-to-right order). The
widget styles hero with `colors.success`, heart+girl with `colors.companion`.

Sleep handoff stays hero-anchored: `dormant_duet_state()` snapshots the hero column
(`SlimeState(x=…)` unchanged); `sleeping_duet_segment(state, prefix, width)` places
hero sleep at the saved column and girl sleep immediately right of it (nudged right
when a longer tip grows under the pair, same rule as today).

### 2.3 Theme color (`theme.py`)

`ThemeColors.companion` — "Slime companion accent — the pink slime girl on the
thinking row." Dark: `LC_PINK`, light: `LC_LIGHT_PINK`. Textual has no equivalent
CSS variable, so the dynamic-theme resolver passes the base palette through (same
treatment as `skill`/`cognition`).

### 2.4 Animation clock (`tui/anim_clock.py`, new)

One `AnimationClock` per App instance, created lazily via `get_anim_clock(app)`
(stored on the app object):

- `subscribe(owner, callback)` / `unsubscribe(owner)` keyed by `id(owner)` with a
  weakref to the owner; dead owners are dropped on tick.
- The clock runs a single `app.set_interval(ANIMATION_INTERVAL_SECONDS)` while it has
  subscribers and stops itself when the last one leaves.
- `ANIMATION_INTERVAL_SECONDS = 0.2` lives in `anim_clock.py`;
  `_RUNNING_SPINNER_INTERVAL_SECONDS` in `messages/_helpers.py` is deleted and all
  four former timer users import the clock constant instead (single source, no alias).

Migrations (behavior-preserving):

| Widget | Former timer | Now |
|---|---|---|
| `LoadingWidget` | `_animation_timer` | subscribe on mount/resume/activate, unsubscribe on unmount/remove/stop; paused keeps the subscription (callback early-returns, unchanged) |
| `CognitionStepWidget` | `_animation_timer` | subscribe in `_maybe_start_running_timer`, unsubscribe in `_stop_animation` |
| `AssistantMessageWidget` | `_dot_animation_timer` | subscribe in `_start_dot_animation`, unsubscribe in `_stop_dot_animation` |
| `PlanQuickViewOverlay` | `_refresh_timer` | subscribe `refresh_content` in `_start_refresh_timer`, unsubscribe in `_stop_refresh_timer` |

Widgets expose an `_anim_subscribed` flag where former code/tests asserted
`_animation_timer is not None`.

### 2.5 Loading row render path (perf)

- **Memoized composition**: `_refresh_line` computes a render key (paused, spinner
  position, duet serial, status, hint extra, interrupt hint, elapsed int, paused
  elapsed, token segment, row width) that predicts the post-advance state, so a tick
  that will advance the animation never compares equal to the last render. Same key →
  skip `Static.update` entirely. (As-built: the separate pad-string cache was dropped —
  the memo eliminates repeated composition anyway, and `" " * n` is trivially cheap.)
- The existing `is_on_screen` gating (advance animation only when on screen; keep
  1 Hz elapsed refresh when off screen) is preserved on the shared clock.

Out of scope: terminal unfocus detection (Textual exposes no reliable TTY focus
event); the clock already auto-stops when its four consumers unsubscribe.

### 2.6 As-built notes

- The clock holds **strong references** (the doc draft's weakref idea was dropped):
  every consumer already has an explicit stop path, and a forgotten subscriber's
  callback must simply stay safe on an unmounted widget. Documented on the class.
- `LoadingWidget.on_mount` subscribes **unconditionally** — Textual reports
  `is_mounted=False` inside `on_mount`, so the guarded `_ensure_animation_timer`
  path never fires from mount (pre-existing quirk, preserved from the timer era).
- `SlimeRunner` grew a `frames` keyword (default `RUN_FRAMES`); the duet passes
  `GIRL_RUN_FRAMES` for the girl. The girl's placement tick parks her at the left
  edge of her half without a hop, so her first render is the stretch frame.

---

## 3. Tasks

- [x] T1 `theme.py`: add `companion` to `ThemeColors`, DARK/LIGHT palettes, dynamic resolver
- [x] T2 `anim_clock.py`: clock + `get_anim_clock`, tests
- [x] T3 `slime.py`: girl/heart sprites, `SlimeDuet`, `DuetFrame`, `run_duet_segment`, `sleeping_duet_segment`; remove `run_slime_segment`/`sleeping_slime_segment`
- [x] T4 `loading.py`: duet rendering (run + paused + sleep), memoized composition, pad cache, clock subscription; rename `dormant_slime_state` → `dormant_duet_state`
- [x] T5 `_ui.py` + `TipRow`: sleeping-duet handoff rename (`display_sleeping_duet`/`take_slime_state` unchanged contract)
- [x] T6 clock migration: `cognition_step.py`, `assistant.py`, `plan_quick_view_overlay.py`, `_helpers.py`
- [x] T7 tests: extend `test_thinking_slime.py`, update `test_thinking_row_spinner.py`, new `test_anim_clock.py`
- [x] T8 verify: ruff + targeted pytest (unit/tui) green

## 4. Records

- 2026-11-30: T1–T8 implemented in one change; see §2 for the as-built behavior.
  Verification: `ruff check` (src+tests) clean, `ruff format` clean, vulture clean,
  `pytest packages/soothe-cli/tests/unit` 1650 passed / 1 skipped. Two real bugs the
  tests caught during implementation: the girl initially rendered hero sprites
  (`SlimeRunner.sprite` hardcoded the hero frame set — fixed via the `frames` kwarg),
  and the girl was advanced twice on her placement tick (double frame toggle).
- 2026-11-30 (user-reported: no sleeping pair after loop end): the handoff renders
  while the tip row is **hidden** (`display=False` during the loop), where
  `content_size.width == 0` — `sleeping_duet_segment` returned `None` and the pair was
  dropped; on re-show there was no repaint (no Resize when the size 0→W transition
  didn't retrigger layout handlers). Fixes: `TipRow.on_show` repaints with the real
  width; long decorative tips truncate with `…` (`_sleeping_pair_overflow`) to make
  room for the pair, while notices keep their full text and the pair waits off-row.
  Regression tests: hidden-handoff repaint, long-tip truncation (stored tip intact),
  notice keeps full text without pair. Full `SootheApp` headless sweep at widths
  110/80/60 confirms the pair renders after the handoff at all widths.
- 2026-11-30 (user request: more variety): encounters now roll — 30% end in a shy
  near-miss (both walk to the anchors, part again, no heart, cooldown applies) — and
  a   25% roll (after each celebration, plus once at duet start) sends the girl off
  the right edge (`EXIT`) for a random 20–900-tick absence (4–180 s) during which
  the hero roams the full row; she returns via `ENTER` walking in from the edge. All randomness is
  stubbed through module-level `_chance` / `_absent_duration` in tests (autouse
  deterministic fixture); a seeded random smoke shows pass-bys, absences, and normal
  meetings interleaving.

## 5. Out of Scope / Follow-ups

- Token-growth tamagotchi (needs unified persistence backend) — rejected for now.
- Additional story beats (tool-call chases, goal-completion fireworks) — new sprites
  plug into `SlimeDuet` phases without widget changes.
