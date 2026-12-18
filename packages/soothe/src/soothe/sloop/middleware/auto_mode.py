"""Inline tool-approval gate for mutating tools.

`AutoModeMiddleware` evaluates every gated tool call in its `after_model`
hook. Deterministic verdicts resolve inline — deny-rule and safety rejects
become instructive error `ToolMessage`s with no interrupt; auto-mode
approvals execute silently. Only human-decision cases emit the standard
`action_requests` interrupt.

In manual mode every judgment escalates to the human instead: safety
failures, deny-rule hits (the operator may override their own rule — the
approval stamps an exact `deny_rule:*` allowlist record the pipeline
honors), and rule-unresolved calls. Manual never rejects on the operator's
behalf, even without an attached human (the interrupt parks the goal).

Rule-unresolved calls that carry security risk hints route to the veritas
leg (`aafter_model`) — the decision-model fast path first, the LLM second —
and an approve mints a loop-scoped grant so repeated shapes never pay for
judgment again. Hint-free in-workspace mutations allow with zero model
calls.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langgraph.types import interrupt

from soothe.events.catalog import TOOL_AUTO_GATE_REJECTED
from soothe.sloop.clarification.dynamic_rules import DEFAULT_GRANT_CAP, LoopGrantStore
from soothe.sloop.clarification.origins import ORIGIN_TOOL_APPROVAL
from soothe.sloop.clarification.protocol import ClarificationRequest
from soothe.sloop.clarification.tool_approval_pipeline import (
    ApprovalResult,
    ToolApprovalPipeline,
    signature_for,
)
from soothe.sloop.middleware.auto_mode_context import AutoModeContext
from soothe.sloop.utils.config_keys import (
    SOOTHE_VERITAS_LOOP_ID_KEY,
    SOOTHE_VERITAS_LOOP_VIEW_KEY,
    read_veritas_loop_view,
)
from soothe.utils.text import truncate_text

logger = logging.getLogger(__name__)

_DESCRIPTION_PREFIX = "Tool execution requires approval"
_SIGNATURE_PREVIEW_CHARS = 120

# Verdicts for a single gated tool call.
VerdictAction = Literal["allow", "reject", "escalate"]

# Canonical gate tokens the veritas leg accepts. The approval question
# solicits exactly one of these tokens; the classifier is an exact match on
# the normalized answer, not a keyword search over prose — prose answers fall
# through to "unknown" and escalate instead of being re-judged here.
_APPROVE_TOKENS = frozenset({"approve", "allow", "proceed", "yes", "approved"})
_DENY_TOKENS = frozenset({"deny", "reject", "pause", "stop", "no", "denied"})


def _classify_veritas_token(answer_text: str) -> Literal["approve", "deny", "unknown"]:
    """Map a veritas answer token to a gate outcome.

    Exact match (case/whitespace normalized) against the canonical token
    vocabulary. Unrecognized prose does not resolve to a verdict — it maps to
    `"unknown"` and the call escalates, so affirmative-looking prose can
    never mint a grant.
    """
    token = (answer_text or "").strip().lower()
    if token in _APPROVE_TOKENS:
        return "approve"
    if token in _DENY_TOKENS:
        return "deny"
    return "unknown"


# Configurable key the executor writes the per-step LoopStateView under
# (single source in `utils/config_keys`; the shared reader lives there too).
_LOOP_VIEW_KEY = SOOTHE_VERITAS_LOOP_VIEW_KEY


class _Verdict:
    """One tool call's gate verdict."""

    __slots__ = ("action", "result")

    def __init__(self, action: VerdictAction, result: ApprovalResult | None = None) -> None:
        self.action = action
        self.result = result


def _loop_view(ctx: AutoModeContext) -> Any | None:
    """Read the per-step LoopStateView from configurable (shared reader)."""
    return read_veritas_loop_view(ctx.configurable)


class AutoModeMiddleware(AgentMiddleware):
    """Inline tool-approval gate. See module docstring."""

    def __init__(
        self,
        pipeline: ToolApprovalPipeline,
        *,
        tools: tuple[str, ...] | list[str] = ("edit_file", "write_file", "delete", "run_command"),
        active_in_bypass: bool = False,
        default_clarification_mode: str = "auto",
        manual_scope: str = "all",
        veritas_answer: Any | None = None,
        dynamic_rules_enabled: bool = True,
        grant_cap: int = DEFAULT_GRANT_CAP,
    ) -> None:
        """Wire the evaluator and gate posture.

        Args:
            pipeline: Shared `ToolApprovalPipeline` (user deny rules + safety).
            tools: Gated tool names; all other tools pass through untouched.
            active_in_bypass: Keep deny rules absolute in bypass mode. Defaults
                to `False` — all tool calls are permitted in bypass mode.
            default_clarification_mode: Fallback when the per-run
                clarification mode is absent from `configurable`.
            manual_scope: `manual_scope` from `ToolApprovalConfig` —
                `all` routes every unresolved gated call to the human,
                `ambiguous_only` auto-approves rule-unresolved calls.
            veritas_answer: Optional shared veritas answerer (decision-model
                fast path + LLM) consulted for L1-unresolved calls carrying
                risk hints. `None` keeps the deterministic behaviour.
            dynamic_rules_enabled: Mint loop-scoped grants on veritas
                approves so repeated shapes skip judgment.
            grant_cap: Upper bound on instance grant records per loop.
        """
        super().__init__()
        self._pipeline = pipeline
        self._tools = frozenset(tools)
        self._active_in_bypass = active_in_bypass
        self._default_mode = default_clarification_mode
        self._manual_scope = manual_scope
        self._veritas_answer = veritas_answer
        self._dynamic_rules = dynamic_rules_enabled
        self._grants = LoopGrantStore(cap=grant_cap)

    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Gate the last AIMessage's tool calls before they execute."""
        prepared = self._prepare(state, runtime)
        if prepared is None:
            return None
        _ctx, last_ai_msg, verdicts = prepared
        return self._apply_verdicts(last_ai_msg, verdicts)

    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Async gate: deterministic verdicts, then the veritas leg."""
        prepared = self._prepare(state, runtime)
        if prepared is None:
            return None
        ctx, last_ai_msg, verdicts = prepared

        if self._veritas_answer is not None:
            view = _loop_view(ctx)
            if (
                view is not None
                and ctx.clarification_mode == "auto"
                and not self._bypass_gate_off(ctx)
            ):
                for i, (idx, tc, verdict) in enumerate(verdicts):
                    if (
                        verdict.action != "allow"
                        or verdict.result is None
                        or verdict.result.stage != "default_approve"
                        or not verdict.result.risk_hints
                    ):
                        continue
                    verdicts[i] = (
                        idx,
                        tc,
                        await self._resolve_ambiguous(tc, ctx, view, verdict.result),
                    )

        return self._apply_verdicts(last_ai_msg, verdicts)

    async def _resolve_ambiguous(
        self,
        tool_call: ToolCall,
        ctx: AutoModeContext,
        view: Any,
        result: ApprovalResult,
    ) -> _Verdict:
        """Route one hint-carrying unresolved call through veritas.

        The decision-model fast path screens first; trusted allow/reject
        resolves inline, everything else falls to the LLM. An approve mints
        a loop-scoped grant; a defer reaches the human when one is attached
        and degrades to an instructive reject otherwise (autopilot parity).
        """
        name = str(tool_call.get("name") or "")
        args = tool_call.get("args") or {}
        if not isinstance(args, dict):
            args = {}
        request = ClarificationRequest(
            questions=(
                # The question solicits a canonical gate token so the
                # veritas answer can be consumed structurally — see
                # `_classify_veritas_token`.
                f"Should the {name} tool call be approved for the current goal? "
                f"Answer with exactly 'approve' or 'deny'.",
            ),
            origin_node=ORIGIN_TOOL_APPROVAL,
            origin_interrupt_id=f"auto:{tool_call.get('id') or name}",
            loop_state=view,
            metadata={"action_requests": [self._action_request(tool_call)]},
        )
        try:
            answer = await self._veritas_answer(
                request,
                thread_id=str(ctx.configurable.get("thread_id") or "") or None,
                loop_id=str(ctx.configurable.get(SOOTHE_VERITAS_LOOP_ID_KEY) or "") or None,
            )
        except Exception:  # noqa: BLE001 — never block the gate on veritas
            logger.warning(
                "[auto_mode] veritas leg failed on tool=%s; keeping deterministic outcome",
                name,
                exc_info=True,
            )
            return _Verdict("allow", result)

        if answer.defer:
            if not ctx.human_attached:
                # Autopilot: no human to decide — degrade to instructive reject
                # (parity with the deterministic escalate path in `_evaluate`).
                reject = ApprovalResult(
                    "reject",
                    "default_approve",
                    f"veritas deferred: {answer.rationale}",
                    rule_id=result.rule_id or result.risk_hints[0],
                )
                self._notify_rejected(name, reject, args)
                return _Verdict("reject", reject)
            escalated = ApprovalResult(
                "escalate",
                "default_approve",
                f"veritas deferred: {answer.rationale}",
                rule_id=result.rule_id or result.risk_hints[0],
            )
            return _Verdict("escalate", escalated)

        token = (answer.answers[0] if answer.answers else "").strip().lower()
        outcome = _classify_veritas_token(token)
        if outcome == "approve":
            if self._dynamic_rules:
                # Prefix (run_command) / signature (path tools) generalization —
                # rule-family grants stay a human-approval concern (executor).
                self._grants.record(name, args, source=answer.source)
            return _Verdict("allow", result)

        if outcome == "deny":
            reject = ApprovalResult(
                "reject",
                "default_approve",
                f"veritas denied: {answer.rationale}",
                rule_id=result.rule_id or (result.risk_hints[0] if result.risk_hints else None),
            )
            self._notify_rejected(name, reject, args)
            return _Verdict("reject", reject)

        # Unknown answer shape — treat as a defer.
        logger.warning("[auto_mode] veritas returned an unmappable answer (%r); deferring", token)
        if ctx.human_attached:
            return _Verdict("escalate", result)
        reject = ApprovalResult(
            "reject",
            "default_approve",
            f"veritas unmappable answer: {answer.rationale}",
        )
        self._notify_rejected(name, reject, args)
        return _Verdict("reject", reject)

    def _prepare(self, state: Any, runtime: Any) -> tuple[AutoModeContext, AIMessage, list] | None:
        """Evaluate gated calls against the deterministic stages."""
        try:
            messages = state["messages"] if state is not None else None
        except (KeyError, TypeError):
            return None
        if not messages:
            return None
        last_ai_msg = next((msg for msg in reversed(messages) if isinstance(msg, AIMessage)), None)
        if not last_ai_msg or not last_ai_msg.tool_calls:
            return None

        gated = [
            (idx, tc)
            for idx, tc in enumerate(last_ai_msg.tool_calls)
            if tc.get("name") in self._tools
        ]
        if not gated:
            return None

        ctx = AutoModeContext.from_runtime(runtime, default_mode=self._default_mode)
        verdicts: list[tuple[int, ToolCall, _Verdict]] = []
        for idx, tc in gated:
            verdicts.append((idx, tc, self._evaluate(tc, ctx)))

        return ctx, last_ai_msg, verdicts

    def _evaluate(self, tool_call: ToolCall, ctx: AutoModeContext) -> _Verdict:
        """Resolve one gated tool call per the decision table."""
        name = str(tool_call.get("name") or "")
        args = tool_call.get("args") or {}
        if not isinstance(args, dict):
            args = {}

        # Bypass with gate deactivated → skip all evaluation.
        if self._bypass_gate_off(ctx):
            return _Verdict("allow")

        allowlist = list(ctx.allowlist)
        if self._dynamic_rules:
            allowlist.extend(self._grants.records)

        try:
            result = self._pipeline.evaluate_action(
                name,
                args,
                workspace_root=ctx.workspace,
                allowlist=allowlist,
                bypass=ctx.bypass,
            )
        except Exception:
            # Fail-safe: pass the call through; the FS permission layer and
            # nano's operation guard still run downstream as backstops.
            logger.warning(
                "[auto_mode] evaluator error on tool=%s; passing through (downstream guards apply)",
                name,
                exc_info=True,
            )
            return _Verdict("allow")

        if result.decision == "reject":
            # Manual mode: a user deny-rule hit escalates to the human
            # (human sovereignty — the operator may override their own
            # rule; approval stamps an exact `deny_rule:*` allowlist record
            # the pipeline honors on re-evaluation). Bypass with
            # active_in_bypass keeps deny absolute even in manual.
            if (
                result.stage == "deny_rule"
                and ctx.clarification_mode == "manual"
                and not ctx.bypass
            ):
                return _Verdict("escalate", result)
            self._notify_rejected(name, result, args)
            return _Verdict("reject", result)

        if result.decision == "escalate":
            if not ctx.human_attached and ctx.clarification_mode != "manual":
                # Autopilot: no human at the other end — instructive reject
                # (parity with the old station degrade-to-reject path).
                self._notify_rejected(name, result, args)
                return _Verdict("reject", result)
            # Manual mode escalates even without an attached human: the
            # interrupt parks the goal awaiting clarification, and a human
            # deciding later (reconnect / channel reply) resumes it. Rejecting
            # on the operator's behalf would violate the manual contract.
            return _Verdict("escalate", result)

        # approve: allowlist/grant override (signature, prefix, or rule family)
        # never re-asks. Rule-unresolved actions route to the human when the
        # mode demands a decision — hint-carrying calls included; in auto mode
        # the hint calls instead go to the veritas leg in `aafter_model`.
        if (
            result.decision == "approve"
            and result.stage == "default_approve"
            and self._needs_human_for_ambiguous(ctx)
        ):
            return _Verdict("escalate", result)
        return _Verdict("allow", result)

    def _bypass_gate_off(self, ctx: AutoModeContext) -> bool:
        """Single owner of "bypass mode with the gate deactivated".

        The aafter_model guard and the per-call skip previously re-spelled
        this conjunction; a one-site edit desynchronized the two.
        """
        return ctx.bypass and not self._active_in_bypass

    def _needs_human_for_ambiguous(self, ctx: AutoModeContext) -> bool:
        """Whether a rule-unresolved gated call still needs a human decision."""
        if ctx.bypass:
            return False
        if ctx.clarification_mode == "manual":
            # Manual routes to the human relay regardless of current
            # attachment: without a live human the interrupt parks the goal
            # (awaiting clarification) instead of silently approving — the
            # fail-open hole is closed by parking, not by rejecting.
            return self._manual_scope == "all"
        return False

    def _apply_verdicts(self, last_ai_msg: AIMessage, verdicts: list) -> dict[str, Any] | None:
        """Interrupt for escalations, strip rejects, apply human decisions."""
        # Human decisions: interrupt once with the standard HITL payload.
        pending = [(tc, v) for _, tc, v in verdicts if v.action == "escalate"]
        decisions: list[dict[str, Any]] = []
        if pending:
            payload = {
                "action_requests": [self._action_request(tc) for tc, _ in pending],
                "review_configs": [self._review_config(tc) for tc, _ in pending],
                "escalated_rule_id": next(
                    (v.result.rule_id for _, v in pending if v.result and v.result.rule_id),
                    None,
                ),
            }
            resumed = interrupt(payload)
            decisions = self._extract_decisions(resumed, expected=len(pending))

        # Strip rejects, apply human decisions to escalated calls.
        revised: list[ToolCall] = []
        artificial: list[ToolMessage] = []
        changed = False
        decision_idx = 0
        verdict_by_idx = {idx: (tc, v) for idx, tc, v in verdicts}
        for idx, tc in enumerate(last_ai_msg.tool_calls):
            entry = verdict_by_idx.get(idx)
            if entry is None:
                revised.append(tc)
                continue
            _, verdict = entry
            if verdict.action == "reject":
                artificial.append(self._reject_message(tc, verdict.result))
                changed = True
                continue
            if verdict.action == "escalate":
                decision = (
                    decisions[decision_idx]
                    if decision_idx < len(decisions)
                    else {"type": "approve"}
                )
                decision_idx += 1
                edited = self._apply_decision(tc, decision, artificial)
                if edited is None:
                    changed = True
                    continue
                if edited is not tc:
                    changed = True
                tc = edited
            revised.append(tc)

        if not changed and not artificial:
            return None
        last_ai_msg.tool_calls = revised
        return {"messages": [last_ai_msg, *artificial]}

    @staticmethod
    def _action_request(tool_call: ToolCall) -> dict[str, Any]:
        name = tool_call["name"]
        args = tool_call.get("args") or {}
        description = f"{_DESCRIPTION_PREFIX}\n\nTool: {name}\nArgs: {args}"
        return {"name": name, "args": args, "description": description}

    @staticmethod
    def _review_config(tool_call: ToolCall) -> dict[str, Any]:
        return {
            "action_name": tool_call["name"],
            "allowed_decisions": ["approve", "reject"],
        }

    @staticmethod
    def _extract_decisions(resumed: Any, *, expected: int) -> list[dict[str, Any]]:
        """Normalize the resume payload into a decisions list.

        Tolerates a mid-flight allowlist change shrinking the re-evaluated
        action list: missing trailing decisions default to ``approve``
        (mirrors the relay's padding rule in ``build_clarification_resume_payload``).
        """
        if isinstance(resumed, dict):
            raw = resumed.get("decisions")
            if isinstance(raw, list):
                decisions = [d for d in raw if isinstance(d, dict)]
                while len(decisions) < expected:
                    decisions.append({"type": "approve"})
                return decisions
        return [{"type": "approve"}] * expected

    @staticmethod
    def _apply_decision(
        tool_call: ToolCall,
        decision: dict[str, Any],
        artificial: list[ToolMessage],
    ) -> ToolCall | None:
        """Apply one human decision. Returns the (possibly edited) tool call,
        or `None` when the call is stripped (reject / respond)."""
        dtype = decision.get("type")
        if dtype == "reject":
            reason = decision.get("message")
            content = (
                f"User rejected the tool call for `{tool_call['name']}` with reason: {reason}"
                if reason
                else (
                    f"User rejected the tool call for `{tool_call['name']}` with id "
                    f"{tool_call['id']}. The tool was not executed. Do not retry this tool "
                    "call unless the user explicitly requests it."
                )
            )
            artificial.append(
                ToolMessage(
                    content=content,
                    name=tool_call["name"],
                    tool_call_id=tool_call["id"],
                    status="error",
                )
            )
            return None
        if dtype == "respond":
            artificial.append(
                ToolMessage(
                    content=str(decision.get("message") or ""),
                    name=tool_call["name"],
                    tool_call_id=tool_call["id"],
                    status="success",
                )
            )
            return None
        if dtype == "edit":
            edited = decision.get("edited_action")
            if isinstance(edited, dict) and edited.get("name"):
                return ToolCall(
                    type="tool_call",
                    name=edited["name"],
                    args=edited.get("args") or {},
                    id=tool_call["id"],
                )
        return tool_call  # approve (and malformed decisions) → keep

    @staticmethod
    def _reject_message(tool_call: ToolCall, result: ApprovalResult | None) -> ToolMessage:
        """Build the instructive error ToolMessage for an inline reject."""
        name = tool_call["name"]
        reason = result.reason if result else "tool approval denied"
        rule = f" (rule={result.rule_id})" if result and result.rule_id else ""
        content = (
            f"Tool call `{name}` was blocked by the tool-approval gate "
            f"(stage={result.stage if result else 'deny_rule'}{rule}): {reason}. "
            "The tool was not executed. Choose a different action or adjust the "
            "arguments; do not retry this exact call unless the goal changes."
        )
        return ToolMessage(
            content=content,
            name=name,
            tool_call_id=tool_call["id"],
            status="error",
        )

    def _notify_rejected(
        self,
        tool_name: str,
        result: ApprovalResult,
        args: dict[str, Any],
    ) -> None:
        """Log and stream-emit an inline reject for observability."""
        sig = signature_for(tool_name, args)
        logger.info(
            "[auto_mode] reject tool=%s stage=%s rule_id=%s signature=%s reason=%s",
            tool_name,
            result.stage,
            result.rule_id,
            truncate_text(sig or "", limit=_SIGNATURE_PREVIEW_CHARS),
            result.reason,
        )
        try:
            from langgraph.config import get_stream_writer  # type: ignore[import]

            writer = get_stream_writer()
            if callable(writer):
                writer(
                    {
                        "type": TOOL_AUTO_GATE_REJECTED,
                        "tool": tool_name,
                        "stage": result.stage,
                        "reason": result.reason,
                        "rule_id": result.rule_id,
                        "signature": truncate_text(sig or "", limit=_SIGNATURE_PREVIEW_CHARS),
                    }
                )
        except Exception:  # noqa: BLE001 — observability only, never fatal
            pass


__all__ = ["AutoModeMiddleware"]
