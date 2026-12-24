# IG-853: Legalize orphan tool messages at the model-call boundary

> Implementation guide for keeping strict OpenAI-compatible providers from
> rejecting a step thread after an inline gate answers a tool call.
>
> **Crate/Module**: `packages/soothe` only — new
> `sloop/middleware/tool_message_wire.py`, `sloop/middleware/__init__.py`,
> `coreagent/builder.py`, new
> `tests/unit/sloop/middleware/test_tool_message_wire.py`
> **Source**: loop 5b10 incident — root step `WHU-01` called `ask_user`, the
> human answered, and every resumed/retried model call failed with
> `Invalid parameter: messages with role 'tool' must be a response to a
> preceding message with 'tool_calls'` until the client disconnected.
> **Related IGs**: IG-852 (resume todo continuation), IG-846 (step-scoped
> clarification recovery), IG-843 (resume-segment evidence)
> **Rules**: package-boundaries.md (PyPI-only nano), code-style.md rule 9
> (structural controls), development-process.md rules 4/5/6
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

Inline gates resolve a tool call without letting `ToolNode` execute it:
`AskUserGateMiddleware.aafter_model` and `AutoModeMiddleware.aafter_model`
both strip the call from `last_ai_msg.tool_calls` and return
`{"messages": [last_ai_msg, *artificial]}` with a synthetic `ToolMessage`
carrying the removed `tool_call_id`. `add_messages` replaces the original
AIMessage by id, so the checkpoint ends up with an assistant turn that has no
`tool_calls` followed by a `role=tool` message. The first `ask_user` call
never exposes this because `interrupt()` raises `GraphInterrupt` before the
hook returns; the human-answer resume does.

`soothe_nano.llm.message.lc_to_litellm_messages` preserves `role=tool` and
`tool_call_id` verbatim, and `PatchToolCallsMiddleware` only patches the
opposite direction (an AIMessage with unanswered tool calls). The provider
therefore rejects the request. The same shape also arises when a model emits
a mixed batch (a real tool call plus a gated one), and when summarization or
truncation drops the dispatching AIMessage but keeps its tool result.

Because retries reuse the interrupted thread, the malformed checkpoint is
replayed on every attempt, so the failure is unrecoverable until the history
is repaired.

## 2. Design

### 2.1 Boundary, not state

`OrphanToolMessageMiddleware` wraps `wrap_model_call` / `awrap_model_call` and
folds each `ToolMessage` whose `tool_call_id` is not in the currently pending
tool-call set into a `HumanMessage` with the same content. A pending set is
seeded by each AIMessage's `tool_calls` and `invalid_tool_calls`, and cleared
by any non-tool message, matching the provider's requirement that a tool
response follow the assistant turn that dispatched it.

This is a wire-only projection: graph state, checkpoints, audit records, and
the TUI tool-result cards keep their original shape. Legalizing at the
boundary also repairs threads already written with the malformed shape, and
covers both inline gates, mixed batches, and truncation side effects with a
single owner. Changing the gates to emit `HumanMessage` instead would drop
the `ask_user` answer card and still leave existing checkpoints broken.

### 2.2 Ordering

The middleware is the last entry of `_host_middleware_suffix()`, hence the
innermost host `wrap_model_call` handler (langchain chains the stack
first-outer, last-inner). Summarization and truncation middleware live in the
nano default stack outside it, so the legalizer sees the final message list
right before the provider call.

### 2.3 Invariants

- Paired tool results are preserved by identity; a legal request is passed
  through unchanged (no `override`).
- Only unpaired tool results change shape; their content is preserved so the
  answer or rejection reason stays visible to the model.
- No content judgement, config keys, or provider-specific branches.

## 3. Review findings

Other issues found while reviewing the resume chain; not addressed here
because they change retry semantics and warrant their own design pass:

- `resume_payload_for_step` is passed to `_resumable_stream` for every
  dispatch/action retry inside `_run_step`, so a retry re-enters with
  `Command(resume=...)` after the interrupt was already consumed and appends
  another `EXECUTION TASK` message. Retries also keep
  `is_clarification_resume=True`, which is why the bad thread was reused.
- `AskUserGateMiddleware.aafter_model` mutates `last_ai_msg.tool_calls`
  in place before returning the state update. It is harmless today because
  `add_messages` replaces the same object by id, but it couples the hook's
  side effect to the reducer's id-matching behavior.
- Non-answer outcomes of `_distribute_answers` (dismissal, malformed args,
  inline retry) produce the same unpaired shape; the wire projection covers
  them along with the answer path.

## 4. Verification

- Nine unit tests: paired history identity, orphan folding, mixed batch,
  intervening human message, empty `tool_call_id`, middleware request
  override/identity, builder installation order, and an end-to-end gate
  resume history checked through `lc_to_litellm_messages`.
- Related suites: `tests/unit/sloop/middleware/`,
  `tests/unit/coreagent/`, `tests/unit/core/loop/clarification/` — 455 green.
- `./scripts/verify_finally.sh`.
