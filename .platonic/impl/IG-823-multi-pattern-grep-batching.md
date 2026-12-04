# IG-823: Multi-pattern grep + resident batching rule

## Context

Loop `01a2411c` (soothe middlewares code review) issued 65 tool results across
32 waves; waves 11–20 were ten consecutive single-`read_file` responses
(~3s each), and grep later fell back to one pattern per call. Measured causes:

1. The `grep` tool description in soothe-deepagents explicitly instructs
   *"To match any of several strings, run a SEPARATE grep for each one"* —
   an anti-batching instruction sitting next to the tool schema.
2. The native `grep` tool accepts exactly one literal pattern, so any
   multi-string search structurally forces N calls (or a regex the tool
   rejects).
3. `rg` supports `-e p1 -e p2` (OR), but the nano redirect treats `-e` as a
   switch the native tool lacks, so those calls stay on `run_command`.

The nano system prompt already carries a strong parallel-call guide
(`_PARALLEL_CALL_GUIDE`); the loop model ignored it for 8 consecutive hops
while the advisory `LookupGuidanceMiddleware` hints were injected every hop.
Compliance of prompt text is capped; the two fixes below remove the *need* to
batch and the instruction that argues against it.

## Part 1 — multi-pattern grep (soothe-deepagents 0.8.7)

### Schema

`GrepSchema.pattern: str | list[str]` — one literal pattern, or a list of
1–8 literal patterns. A line matches when it contains ANY of the patterns
(OR, identical to `rg -e p1 -e p2`). Empty list, empty entries, and more than
8 entries are rejected by the schema.

AND semantics (all patterns must hit the same line) are out of scope: no
single-`rg` invocation provides them, and the orchestrator-level merge would
be a different tool.

### Backend

- `ripgrep_search`: build `rg --json -F -e p1 -e p2 -- <path>`; the JSON
  stream already merges all patterns into one result set, so downstream
  formatting and truncation caps are unchanged.
- `python_search`: run the existing per-pattern substring scan once per
  pattern and union the results, deduped by `(path, line_number)` in
  first-pattern order.
- `regex_literal_hint` takes the pattern list and fires when any entry
  contains metacharacters.

### Tool description

Remove the separate-grep instruction; document the list form:

- "To match any of several strings, pass them as a list:
  `grep(pattern=["AutoModeMiddleware", "LookupGuidance"])`."
- Keep the no-regex / literal warning unchanged.

### Tests

- rg path: two patterns each contribute matches; union is deduped; a pattern
  matching nothing does not fail the call.
- Python fallback: union + dedupe parity with the rg path.
- Schema: string form, list form, empty list / empty entry / >8 rejected.
- Description guard: the template no longer contains the separate-grep line.

## Part 2 — rg redirect alignment (soothe-nano 2.1.13)

- Add `-e` / `--regexp` to `_RG_NATIVE_EQUIVALENT_FLAGS` in
  `tool_optimization.py`; move `rg -e foo -e bar src` from the
  not-redirected to the redirected test set.
- Regex alternation (`rg 'a|b'`) stays allowed: a literal OR cannot reproduce
  it.
- nano floors `soothe-deepagents>=0.8.7` (the redirect is only correct once
  the native tool accepts lists).

## Part 3 — resident batching rule (soothe)

`THREAD_POLICY` → "Tool use hygiene" gains one bullet carrying the batching
rule with the real-dependency carve-out (search → read its hits is
sequential; independent reads and searches are one response). Two lines;
nano's generic parallel guide stays untouched, this adds the carve-out the
generic guide lacks.

The existing *"After ~5 search/read calls without a mutating action …"* bullet
is rewritten: the fixed count duplicates the config-driven convergence hint
(`lookup_convergence_threshold`), and thresholds belong in config. The bullet
keeps the evidence-sufficiency rule without the number.

No new config keys — static prompt text only.

## Release train

1. soothe-deepagents 0.8.7 (patch): lint + tests green, push, tag, GitHub
   Release, PyPI confirm.
2. soothe-nano 2.1.13 (patch): deepagents floor + redirect change, same gates.
3. soothe: THREAD_POLICY bullet, floors `soothe-nano>=2.1.13`, verify_finally,
   release 1.4.10.

## Effect measurement

Re-run a comparable review goal and diff the wave distribution from
`audit.db` (`tool_result` timestamps → wave clustering, as in the loop
analysis): expect multi-pattern greps to appear (1 call for N patterns) and
the single-lookup wave streaks to shorten. Prompt-rule compliance is not
guaranteed — the structural lever here is N calls → 1.

## Risks

- Wire-visible tool schema change, additive: `pattern` as a plain string
  remains valid, so existing clients and prompts keep working.
- Model compliance with the resident rule is still not guaranteed; the
  heavier structural levers (readonly-GP delegation for investigation steps,
  composite symbol/search tools) remain future design work.
