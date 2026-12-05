# Implementation Guide: Step-Completion Card — Last Agent Message Branch

> Implementation guide for surfacing the step's last agent message (ledger-resolved
> final assistant text) on the step-completion cognition card, end-to-end: engine →
> wire → daemon → host/CLI card binder → collapsible TUI branch.
>
> **Crate/Module**: `soothe/sloop/engine/execute/{step_wave_types,executor}.py`,
> `soothe/sloop/stations/execute/execute.py`, `soothe/sloop/utils/events.py`,
> `soothe/runner/_runner_strange_loop.py`, `soothe/display/{transcript_types,card_binder}.py`,
> `soothe_cli/display/card_binder.py`, `soothe_cli/tui/widgets/messages/cognition_reason.py`,
> `soothe_cli/{commands/binding,runtime/turn/events}.py`
> **Related IGs**: IG-764 (step-thread surfacing consolidation), IG-813 (thinking row / card context)
> **Language**: Python 3.11+ (Textual; no new dependencies)
> **Repos**: soothe monorepo, `packages/soothe`, `packages/soothe-cli`, submodule `client/python`

---

## 1. Overview

### 1.1 Purpose

The step-completion cognition card (`cognition_reason`) previously showed only the
step summary. The user wants the step's **last agent message** — the ledger-resolved
final assistant text for the step — surfaced on the card as a one-level collapsible
branch (default collapsed; click the card title to toggle; chevron indicator).

### 1.2 Decisions

| Decision | Choice |
|---|---|
| Branch expansion | One level only, default collapsed; toggle by clicking the card title row (mirrors `CognitionStepMessage`) |
| Indicator | Chevron glyph: `get_glyphs().expand` (▶) collapsed / `g.collapse` (▼) expanded, `theme.SECONDARY_TEXT_STYLE` |
| Message source | Ledger-resolved final assistant text (`_build_step_report_pair_content`'s `ai` half); display-only — no extra ledger write |
| Empty state | Branch inert when message empty: no chevron, no toggle |
| Daemon | No code changes — `LoopCardManager._ingest_stream_tuple_now` generically normalizes `soothe.cognition.*` frames |

### 1.3 Constraints

- `MessageData` mutations must stay within the `UPDATABLE_FIELDS` whitelist for
  `soothe.card.updated/finalize` events.
- `packages/soothe/src/soothe/display/transcript_types.py` and
  `client/python/src/soothe_client/display/transcript_types.py` must remain
  byte-identical (CLI imports the `soothe_client` copy).
- Themed Markdown body render must be preserved (an earlier design that inlined the
  chevron into the Markdown body was rejected because it dropped Markdown styling).

---

## 2. Data Contract

Field names per layer (keep consistent):

| Layer | Field | Type / Default |
|---|---|---|
| Event/wire (`StepCompletionReport`, `LoopAgentReasonEvent`, `step_completion_report` emit payload, `soothe.cognition.strange_loop.reasoned` event dict) | `last_agent_message` | `str = ""` |
| `MessageData` (COGNITION_REASON card) | `cognition_plan_last_message` | `str \| None = None`; added to `UPDATABLE_FIELDS` |
| Widget ctor kwarg → attr | `last_agent_message` → `_last_agent_message` | `str = ""`; expand state `_branch_expanded: bool = False` |

## 3. Data Flow

```
Executor._execute_parallel
  └─ per-step completion_report_tasks: dict[str, asyncio.Task[StepCompletionReport | None]]
       └─ Executor._step_completion_report()          (new)
            wraps _summarize_step_completion_report()
            last_agent_message = _build_step_report_pair_content() ai half
            (via _resolve_execute_step_ledger_ai_content; None when summary is
             None — eval steps, toolless direct replies, empty pairs)
  └─ yield report
       └─ execute station emits step_completion_report {"last_agent_message": ...}
            └─ _runner_strange_loop.py → LoopAgentReasonEvent(last_agent_message=stripped)
                 (wire type soothe.cognition.strange_loop.reasoned)
                 └─ daemon: NO changes (generic soothe.cognition.* normalization)
                      └─ host card_binder.convert_event_to_message_data (reasoned branch)
                           cognition_plan_last_message = last_agent_message or None
                            ├─ CLI runtime/turn/events.py _handle_reasoned → widget ctor
                            ├─ CLI commands/binding.py round-trip (both directions)
                            └─ card_to_wire_dict / card_from_wire_dict (dataclasses.asdict
                               / MessageData(**payload)) — serialize automatically
```

## 4. Widget Design (`cognition_reason.py`)

- `_ReasonBranchBody(Static)` below the title row; hidden via `-branch-collapsed`
  CSS class AND inline `display` attr (mirrors `CognitionStepMessage` pattern).
- Chevron in its own `Static` in the title row (preserves themed-Markdown body).
- `_render_branch()`: themed Markdown via cached `resolve_markdown_theme_parts`;
  plain fallback = `_card_body_gutter()` + `circle_empty` gutter per line, muted tone.
- Click handling mirrors `CognitionStepMessage`: `_click_is_on_title_row`
  (event.widget is header Static, or event.widget is self within header.region),
  `event.stop()`, `screen_has_text_selection` guard, then `toggle_branch()`.
- Branch inert when `_last_agent_message` is empty.

## 5. Testing

| Test file | Scope |
|---|---|
| `packages/soothe/tests/unit/wire/test_card_binder_reasoned_last_message.py` (new) | 3 tests: binder extraction of `last_agent_message` → `cognition_plan_last_message` |
| `packages/soothe/tests/unit/core/loop/orchestrator/stations/test_execute_steps_completion_report.py` (extended) | station emit payload carries the field |
| `packages/soothe/tests/unit/core/loop/engine/execute/test_executor_toolless_gates.py` (+`test_step_completion_report_carries_last_agent_message`) | executor sets the field from the ledger-resolved ai content |
| `packages/soothe/tests/unit/core/loop/engine/execute/test_executor_clarification_pause_cost.py` (+assertion) | `report.last_agent_message == "Done."` |
| `packages/soothe-cli/tests/unit/tui/test_cognition_reason_collapsible.py` (new) | 6 widget tests: default collapsed, toggle, chevron, empty-inert, click-target, round-trip |
| `packages/soothe-cli/tests/unit/tui/test_cognition_plan_message_store.py` (+2 round-trip tests) | binding round-trip persistence (collection previously blocked by a pre-existing circular import — resolved by removing the dead re-export of `message_from_widget`/`message_to_widget` from `tui/widgets/message_store.py`, the sole edge closing the `binding → tui/__init__ → app chain → message_store → binding` cycle) |

Known pre-existing issue (resolved 2026-12-05): collecting
`test_cognition_plan_message_store.py` previously failed via
`soothe_cli.commands.binding` → `tui.hitl_vocabulary` → `tui/__init__` → app chain →
`message_store` → back to `binding`. Root cause: `message_store.py` re-exported
`message_from_widget`/`message_to_widget` from `commands.binding` without using
them (no consumer imported these names via `message_store`). Removing the dead
re-export broke the cycle; the full `soothe-cli` unit suite passes (1761 passed,
1 skipped).
