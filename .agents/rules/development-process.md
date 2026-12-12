# Development Process

> Binding rules for how work is planned, implemented, and verified. Compliance is mandatory.

## Design Docs
- **Substantial work**: Create a design doc in `.platonic/impl/` (`IG-XXX-brief-title.md`)
- **Minor changes**: No design doc — commit/PR context suffices

## Ecosystem First
Check `langchain-core`, `langchain-community`, `deepagents` before implementing anything:
- Tools: `BaseTool`, `@tool` · Subagents: `SubAgent`, `CompiledSubAgent` · MCP: `langchain-mcp-adapters` · Memory: `deepagents.MemoryMiddleware`

## Test Location
Tests go in `packages/<pkg>/tests/unit/` or `tests/integration/` — NOT root `tests/`.

## Verification Required
`./scripts/verify_finally.sh` before ANY commit. Zero lint errors, all tests pass.

### Green-run cache (no verbose re-verification)
The script caches a successful run in `.git/verify_finally/last-green`, keyed by a fingerprint of the working tree (tracked + untracked source/config), the script itself, and tool versions. **Never skip the command** — always run it before a commit:
- If code changed since the last green run (or the previous run failed), it runs the full suite normally.
- If nothing changed, it prints a short `cache` section and exits green — do not re-run with `--force`, do not re-read logs, do not demand verbose output. A cached green is equivalent to a full green.
- `--force` (or `--fix`) bypasses the cache; use only when a full run is genuinely wanted (e.g. flaky-test suspicion, environment/toolchain change).
- A `--quick`/`--deps` green does not satisfy a full-run gate: cache keys are mode-specific.

## Commit Splitting (MUST)
Prefer **semantically splittable multiple commits** when committing soothe code: split the work into the smallest set of self-contained commits, each with one coherent purpose, a clear commit message, and a green `./scripts/verify_finally.sh` run. Split by semantic boundary (feature, fix, package, docs/config), not by arbitrary file count; never split a change that cannot stand on its own. Use a **single commit only when the user explicitly asks for one** — otherwise default to multiple commits whenever the work is semantically splittable.

## After Code Impl: Cleanse → Verify → Fix (MUST)
Before marking work done, every time:
1. **Ask user** whether to cleanse legacy code, compat shims, and dead code related to the change.
2. **Cleanse** (if approved) — remove superseded helpers, unused exports, duplicate paths, compat shims, stale tests/docs. Deletion/consolidation only; **no behavior rewrites**.
3. **Verify** — `./scripts/verify_finally.sh` (a cached green for an unchanged tree counts; no verbose re-run)
4. **Fix to green** — lint, format, tests, vulture. Re-cleanse if fixes leave new dead code, then re-verify until green.

## DO NOT Cheat Tests
Fix the implementation, not test expectations. "Passing tests" ≠ "Working correctly."

## Dead Code & Legacy Removal (MUST)
- When touching a module for any reason, remove dead code, backward-compatibility shims, and superseded helpers *in the same change* — do not leave them for a future cleanup pass.
- Run vulture (via `./scripts/verify_finally.sh`) and act on findings ≥90% confidence. Unreachable branches, unused imports, and orphaned functions are removed, not suppressed with `# noqa`.
- Do not add backward-compatibility aliases (`old_name = new_name`, `_v1` suffixes, `@deprecated` shims). When an API changes, update all call sites in the monorepo and delete the old surface.
- Do not leave `# TODO: remove this`, `# legacy`, `# backward compat`, or `# deprecated` markers in the codebase. Either remove the code or track it as a design doc — comments are not a backlog.
- Vulture-whitelisted entries in `vulture_whitelist.txt` must include a one-line reason. Review the whitelist periodically; remove entries whose code was deleted.

## Workflow
1. **Plan**: Explore codebase → ask when alternatives exist → ExitPlanMode for approval
2. **Implement**: Place code per package-boundaries rules → check ecosystem → follow patterns → `make lint`
3. **Cleanse → Verify → Fix** (Critical Rule 6 — MUST after every code impl): remove related legacy/dead code **without changing existing functionality**, then `./scripts/verify_finally.sh` (short cached output is fine when the tree is unchanged), then fix until green
4. **GitHub Actions / `gh` CLI**: Use the `GH_TOKEN` env var
