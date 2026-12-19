# IG-849: B6 rails/workspace/security fidelity and simplification batch

> Implementation guide for the B6 review batch (P0 fidelity defects + A-series
> behavior-invariant simplifications). Line references verified against HEAD
> `800689e69`.
>
> **Crate/Module**: `packages/soothe/src/soothe/rails` (`builtins_exec.py`,
> `guards.py`, `selector.py`, `interpreter.py`),
> `workspace/sync` (`manager.py`, `dirty_tracker.py`, `workspace.py`),
> `security/daemon_kill_guards.py` + `tests/unit/{rails,workspace,security}`.
> **Rules**: development-process.md rules 1/4/5/6/19/20; code-style.md rules
> 9/17/18; package-boundaries.md rules 7b/16.
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

B6 measures 13,721 lines in 67 files. An AST import scan found zero imports of
`soothe_daemon`, `soothe_cli`, or `soothe_client` in the batch, so package
boundaries are clean. The invariant-first lens found four copies that had
drifted from their single source of truth and one closure that froze a config
value at first install. Where the drift is observable it is a fidelity defect;
where copies remain identical it is a simplification opportunity.

## 2. Fidelity defects (P0, operator-approved)

### 2.1 `_worktree_support` recurses into itself

`builtins_exec.py:405-411` called `self._worktree_support(state, repo)` from
its own body; six call sites (`:1453`, `:1486`, `:1778`, `:2059`, `:2209`,
`:2385`) therefore raised `RecursionError` on any verb that consults the
worktree gate. `git show ed17cdaff^:.../builtins_exec.py` supplies the
pre-drift predicate: `state.worktrees_enabled and repo is not None and
_is_git_repo(repo)`. Restored verbatim; the method remains the single owner of
the compound gate.

### 2.2 Run-id validation diverges from the sync backend

`manager.py` carried a private `_RUN_ID_RE` accepting `a..b`, while
`workspace/sync/paths.py:validate_path_component` (used by the fsspec backend)
rejects any `..` sequence and accepts `.hidden`. `a..b` is not a traversal by
`pathlib` but is a traversal-shaped name that the two layers disagreed on. The
manager now calls `validate_path_component(run_id, name="run_id")`; its private
regex is deleted.

### 2.3 Scan-detected escaping symlinks are checkpointed as dirty

`mark_dirty()` rejects symlinks whose target escapes the root, but `_diff()`
(stat-scan path) created every changed entry with the default `status="dirty"`.
`get_dirty()` then handed the symlink to the checkpoint writer, which failed
with a partial-commit error. `_diff` now asks `_is_rejected_symlink()` (a
`os.lstat` + `_is_symlink_escaping` probe that logs the rejection) and sets
`status="rejected_symlink"` for both new and already-tracked entries.

### 2.4 Kill-protection port is frozen at first install

`ensure_daemon_kill_guards_installed(port=...)` bound `port` into the lambda
registered with nano, but the `_installed` latch returns early on later calls;
a host that installs the guards before applying its configured port stays
pinned to `8765`. `_current_port` is now module state that the once-registered
closure reads at refusal time, and every install call refreshes it. Exactly one
hook is registered.

## 3. Behavior-invariant simplifications (A-series)

1. `RailJobState.max_feedback_rounds` replaces the literal `8` at
   `builtins_exec.py:327`, `guards.py:82` and `interpreter.py:419`.
2. `_slices_spawn_ok(view)` owns the five-clause slice-spawn gate shared by
   `_resolve_slices_ready_to_spawn` and `_resolve_ready_for_next_wave`; the
   reasoning strings and the `_fanout_mode` short-circuit stay put.
3. `selector.py` hoists `allowed` and `candidate_ids` once per resolution
   instead of recomputing them in five return paths.
4. `workspace.py` derives `keep_roots` from `DEFAULT_WATCHED_SUBDIRS` instead of
   spelling `{"input", "working", "output", ".soothe"}`.
5. `daemon_kill_guards.py` reads the effective port from module state; see
   §2.4 (fix and consolidation are the same change).

## 4. Cleanse outcome

Operator-approved full cleanse (deletion/consolidation only, no behavior
rewrites). Removed: the private `_RUN_ID_RE` and its `re` import; the six
six-clause gate copies folded into `_slices_spawn_ok`; five duplicated
`candidate_ids` list constructions. `vulture` at ≥90% reports no dead code in
the touched modules. Retained with evidence: `_resolve_ready_for_next_wave`
is a live compat path registered for the `ready_for_next_wave` YAML condition
(`guards.py:611`) — deleting it changes rail YAML behavior, so it is a
decision item, not cleanse material.

## 5. Nail-first order and verification

1. `test_worktree_support.py`, the `a..b` / `.hidden` run-id nails, the
   scan-symlink status nail, and the later-install port nail were written and
   observed failing before product edits: `6 failed / 0 passed (0.90s)`,
   including `RecursionError`, `DID NOT RAISE`, `status == 'dirty'` and
   `msg is None`.
2. Directed `tests/unit/rails tests/unit/workspace tests/unit/security`:
   183 passed; wider `tests/unit`: 3840 passed, 16 skipped.
3. `ruff format` / `ruff check` on touched files, then
   `./scripts/verify_finally.sh --force` full green before pathspec commits.

## 6. Decision items deferred to this doc

- `diagnose` double-scan TOCTOU caveat: one pass reads a snapshot that a later
  pass re-reads; merging them changes which observation wins.
- Verb-registry bypass: some builtins dispatch recipes without consulting the
  registry; unifying changes dispatch order.
- Orphan/streaming backend fallback: the two fallback paths disagree on error
  surfacing; choosing one changes observability.
- Broad `__all__` changes: public-exposure reductions are hard breaks, not
  behavior-invariant simplifications.

## 7. Risk gradient

The four fixes touch a gate predicate, an input validator, a status stamp and a
closure read; each is nailed and each leaves the surrounding contract intact.
A1–A4 are local single-source-of-truth substitutions. No persistence schema,
wire contract, or package boundary changes.
