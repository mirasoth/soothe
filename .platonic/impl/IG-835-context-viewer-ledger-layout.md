# IG-835 — /context viewer: moderate window and Context Engine ledger layout

## Problem

The `/context` modal filled 96 columns × 84% of the terminal height. On a
normal terminal the goal DAG body was almost entirely empty black space, and
the screen showed only token usage, a goal count, and "No goals in context
engine". The Context Engine's ledger — the message history that projection is
built from — was not displayed at all, and goal DAG rows omitted status and
relationship edges (`depends_on`, `informs`, `conflicts_with`, `parent_id`)
even when the daemon supplied them.

## Design

### 1. Moderate window

- `ContextViewerScreen > Vertical`: 88 columns (`max-width: 92%`), 24 rows
  (`max-height: 76%`), padding `0 1`. The compact breakpoint drops from
  116×32 to 96×28, and compact mode uses 96% width / 86% height.
- Split the body into two independently scrollable regions: the existing
  DAG/steps/global body (`1fr`) and a fixed 9-row ledger pane with a top
  border. A one-line section label names the active upper view.
- `L` toggles focus between the upper body and the ledger pane; scroll actions
  (`j/k`, page, `g/G`) act on whichever body has focus. Footer advertises
  `L ledger`, help lists the key.

### 2. Context Engine ledger

- `LedgerSnapshot` / `LedgerMessage` in `context_data.py` normalize the
  `loop_history_fetch` response: display cards from each goal segment plus
  the live card tail, in ledger order. Each row carries an abbreviated id,
  card kind, tool/step/plan status, goal scope, and a single-line content
  preview. Keep the last `LEDGER_MESSAGE_LIMIT` (40) rows; report total,
  goal count, and live count in the header with a "N earlier messages" hint.
- `LedgerPanel` renders the header and abbreviated rows, colored by status.
  `load_ledger_snapshot()` shares the `_fetch_loop_history()` helper with
  `load_ce_goals()`, so no new RPC method or wire schema is introduced.
- The viewer refreshes the ledger snapshot on every timer tick / forced
  refresh in both loop and global modes.

### 3. Dependencies and status

- `_goal_viewer_dict()` normalizes `depends_on`, `informs`,
  `conflicts_with`, and `parent_id` (list, tuple, string, or dict shapes)
  alongside the existing CE-shaped fields.
- `GoalDagPanel` renders status text per goal row plus indented
  `depends on:` / `informs:` / `conflicts with:` / `parent:` lines with
  abbreviated ids. Step DAG rows already render `depends:` and `exec:`
  lines; the global forest keeps its loop → goal → step hierarchy.

## Verification

- Unit tests in `packages/soothe-cli/tests/unit/tui/test_context_viewer.py`
  cover relationship normalization, DAG status/edge rendering, ledger
  snapshot capping and previews, empty states, and the `L` focus toggle.
- `./scripts/verify_finally.sh`.
