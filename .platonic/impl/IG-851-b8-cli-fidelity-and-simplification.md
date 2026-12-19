# IG-851: B8 CLI fidelity and simplification batch

> Implementation guide for the B8 review batch (one P0 fidelity defect +
> A-series behavior-invariant simplifications). Line references verified
> against HEAD `800689e69`.
>
> **Crate/Module**: `packages/soothe-cli/src/soothe_cli` (`runtime/headless`,
> `display`, `tui`) + `tests/unit/runtime`.
> **Rules**: development-process.md rules 1/4/5/6/19/20; code-style.md rules
> 9/17/18; package-boundaries.md rules 7b/16.
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

B8's CLI scope measures 54,589 lines in 157 files, plus 34,688 lines of tests
in 171 files. `_handle_tool_message` and `_handle_tool_message_dict` are two
copies of the same tool-result tail; the object path had headless and verbosity
short-circuits that the dict path lost. Where that divergence is observable it
is a fidelity defect; the other copies are still identical and are
simplification opportunities.

## 2. Fidelity defect (P0, operator-approved)

`_handle_tool_message_dict` ran the full dedup / pending-call finalize / render
pipeline even when `_headless_output` is set. A headless dict `ToolMessage`
therefore consumed `emitted_tool_result_ids`, could emit into
`emitted_tool_call_ids`, and mutated `pending_tool_calls` — state that survives
into later turns even though no renderer is called. The headless early return
now sits at the top of the dict path, matching the object path. The nail
asserts `emitted_tool_result_ids`, `emitted_tool_call_ids` and
`pending_tool_calls` are unchanged and `renderer.calls == []`; it failed with
`assert {'tc-headless-dict'} == set()` before the fix.

## 3. Behavior-invariant simplifications (A-series)

1. `_handle_tool_result` holds the verbatim shared tail (dedup, brief, pending
   finalize, payload/error inference, renderer emission); both message shapes
   normalize their inputs and delegate. `_handle_tool_message` keeps its two
   short-circuits at its own call site.
2. `display/card_binder.py` replaces only the 6 literals byte-identical to
   `soothe_client.core.events` constants. `strange_loop.reasoned` and
   `.step.retry` literals are left alone. **Single-sided declaration**: the
   CLI binder is changed alone; `soothe/src/soothe/display/card_binder.py` is
   the host-axis twin and already consumes `soothe/events/catalog.py`
   constants, so it has no literals to replace.
3. `build_user_message_parts` owns the styled-span recipe shared by
   `UserMessage.render` and `PinnedGoalBar.render`. `Content.assemble(*parts)`
   and `assembled.truncate(...)` stay at their own call sites.
4. `_read_existing_file_text` is used at the 6 mutually exclusive file-change
   renderer sites. The `delete_file` branch's `read_text` / `except
   (OSError, UnicodeDecodeError)` behavior is preserved by
   `read_physical_file_text` → `_safe_read`.
5. `_route_pending_main_tools_to_orphans` carries `(item, orphan)` out of the
   predicate instead of recomputing `_orphan_card_for_tool_call` in the loop;
   `take_pending_main_tools_matching` still keeps unmatched items buffered.

## 4. Cleanse outcome

Operator-approved full cleanse (deletion/consolidation only). Removed: the
duplicated tool-result tail, 6 duplicated event literals, the duplicated
styled-span builder, 6 duplicated file-read blocks, the duplicated orphan-card
lookup, and the now-unreachable re-buffer branch. `vulture` at ≥90% reports no
dead code in the touched modules. Ruled out as cleanse candidates:
`chat_input.py`'s `_NEWLINE_KEYS` is already single-sourced; `text_extract.py`
twins are intentionally single-sided by the import boundary; the CLI
`card_binder.py` is live (`tui/app/_history.py`, `tui/app/_messages_mixin.py`,
`tests/unit/tui/test_convert_messages_to_data.py`).

## 5. Nail-first order and verification

1. `test_headless_tool_message_dict_leaves_result_state_untouched` was added
   and observed failing before the product edit.
2. `tests/unit/runtime/test_event_processor.py`: 35 passed (1 failed before).
3. `tests/unit/runtime tests/unit/tui`: 1780 passed, 1 skipped, 1 warning (a
   pre-existing unawaited-coroutine warning in `test_clipboard_image_paste.py`).
4. `ruff format` / `ruff check` on touched files, then
   `./scripts/verify_finally.sh --force` full green before pathspec commits.

## 6. Decision items deferred to this doc

- CLI twin dead mass: whether to retire the host-side display binder copy is a
  cross-axis contract decision, not a local deletion.
- `[bug-2]` CLI/Core semantic drift in the two `card_binder.py` copies: aligning
  the divergent branches changes observable display behavior.
- `textual_adapter.execute_task_textual` giant-function split: a large
  refactor with its own risk profile; out of scope for an invariant batch.

## 7. Risk gradient

The P0 fix is an early return guarded by an existing flag and nailed on all
three state sets. A1–A5 are local extractions preserving call order, payload
shapes and call-site-specific operations. No wire contract, persistence
schema, or package boundary changes.
