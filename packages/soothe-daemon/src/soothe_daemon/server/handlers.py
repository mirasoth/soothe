"""Client connection handling for the daemon."""

from __future__ import annotations

import contextlib
import hashlib
import logging
from typing import Any

import websockets.exceptions
from soothe.events import ERROR

from soothe_daemon.bootstrap.logging import set_client_id, set_loop_id
from soothe_daemon.protocol import ErrorCode, build_error_response, validate_message
from soothe_daemon.protocol.router import (
    _coerce_loop_input_text,
    _queue_options_from_daemon_message,
)
from soothe_daemon.runtime.loop_dispatcher import LoopInputMessage

# Import RPC command handlers (RFC-454)
from soothe_daemon.server.commands import (
    _cmd_cancel,
    _cmd_clear,
    _cmd_config,
    _cmd_cron_add,
    _cmd_detach,
    _cmd_exit,
    _cmd_history,
    _cmd_memory,
    _cmd_plan,
    _cmd_policy,
    _cmd_quit,
    _cmd_resume,
    _cmd_review,
    _cmd_thread,
    _handle_command_request,
    _send_command_response,
)

logger = logging.getLogger(__name__)


class DaemonHandlersMixin:
    """Client connection handling and query execution mixin.

    Mixed into `SootheDaemon` -- all `self.*` attributes are defined
    on the concrete class.
    """

    # Attach RPC handlers to mixin (RFC-454)
    _handle_command_request = _handle_command_request
    _send_command_response = _send_command_response
    _cmd_clear = _cmd_clear
    _cmd_exit = _cmd_exit
    _cmd_quit = _cmd_quit
    _cmd_detach = _cmd_detach
    _cmd_cancel = _cmd_cancel
    _cmd_memory = _cmd_memory
    _cmd_policy = _cmd_policy
    _cmd_history = _cmd_history
    _cmd_config = _cmd_config
    _cmd_review = _cmd_review
    _cmd_plan = _cmd_plan
    _cmd_thread = _cmd_thread
    _cmd_resume = _cmd_resume
    _cmd_cron_add = _cmd_cron_add

    async def _send_client_message(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Send a direct response to a specific client when possible.

        Handles normal client disconnects gracefully without logging errors.
        """
        try:
            session = (
                await self._session_manager.get_session(client_id)
                if isinstance(client_id, str)
                else None
            )
            if session is not None:
                await self._session_manager.send_to_client(session, msg)
        except websockets.exceptions.ConnectionClosedOK:
            # Normal disconnect (code 1000) - expected, no error logging
            logger.debug("Client %r disconnected normally", client_id)
        except (websockets.exceptions.ConnectionClosedError, ConnectionError):
            # Abnormal disconnect - log as warning without full traceback
            logger.debug("Client %r disconnected unexpectedly", client_id)
        except Exception:
            # Unexpected error - log with full traceback
            logger.debug("Failed to send direct response to client %r", client_id, exc_info=True)

    async def _handle_client_message(self, client_id: str, msg: dict[str, Any]) -> None:
        """Handle a message from a client (WebSocket transport).

        Validates the message at the transport boundary before
        dispatching to the router.
        """
        errors = validate_message(msg)
        if errors:
            error_msg = build_error_response(
                ErrorCode.INVALID_PARAMS,
                "Invalid params",
                request_id=msg.get("request_id") or msg.get("id"),
                data={"errors": errors},
            )
            await self._send_client_message(client_id, error_msg)
            return
        await self._message_router.dispatch(client_id, msg)

    async def _handle_follow_on_signal(
        self, loop_id: str, msg_type: str, msg: dict[str, Any]
    ) -> None:
        """Handle a unified goal follow-on handoff signal (never starts a turn).

        - ``follow_on_park``: record a user-confirmed handoff minted by the
          engine's follow-on branch. The registry survives daemon restarts
          because park entries are durable dispatcher rows replayed by
          ``recover_pending_inputs``.
        - ``follow_on_confirm``: validate the handoff id against the parked
          record, consume it, and enqueue the continuation goal turn (agent
          mode, or plan mode when ``as_mode="plan"``).
        - ``follow_on_dismiss``: drop the parked handoff.
        """
        follow_on_id = str(msg.get("follow_on_id") or "").strip()
        pending = self._pending_follow_ons.get(loop_id)

        if msg_type == "follow_on_park":
            follow_on = msg.get("follow_on")
            parked_id = str((follow_on or {}).get("follow_on_id") or "").strip()
            if (
                not isinstance(follow_on, dict)
                or not parked_id
                or not str(follow_on.get("goal_prompt") or "").strip()
            ):
                logger.warning("[follow_on] ignoring malformed park loop=%s", (loop_id or "?")[:16])
                return
            # RFC-LOOP-031 D9: a new park never silently overwrites an
            # unconfirmed one — the older handoff is voided explicitly at the
            # durable layer so a restart cannot resurrect it.
            if pending is not None and str(pending.get("follow_on_id") or "") != parked_id:
                logger.warning(
                    "[follow_on] replacing unconfirmed park loop=%s old=%s new=%s",
                    loop_id[:16],
                    pending.get("follow_on_id"),
                    parked_id,
                )
                await self._delete_follow_on_park_rows(loop_id, keep_follow_on_id=parked_id)
            self._pending_follow_ons[loop_id] = dict(follow_on)
            logger.info("[follow_on] parked loop=%s follow_on=%s", loop_id[:16], parked_id)
            return

        if msg_type == "follow_on_dismiss":
            if pending and (not follow_on_id or pending.get("follow_on_id") == follow_on_id):
                dismissed_id = str(pending.get("follow_on_id") or "").strip()
                self._pending_follow_ons.pop(loop_id, None)
                await self._delete_follow_on_park_rows(loop_id, follow_on_id=dismissed_id or None)
                logger.info(
                    "[follow_on] dismissed loop=%s follow_on=%s",
                    loop_id[:16],
                    follow_on_id or dismissed_id,
                )
            else:
                logger.debug(
                    "[follow_on] dismiss without matching parked handoff loop=%s", loop_id[:16]
                )
            return

        # follow_on_confirm
        if not pending:
            logger.warning(
                "[follow_on] confirm without parked handoff loop=%s id=%s",
                loop_id[:16],
                follow_on_id,
            )
            return
        if follow_on_id and pending.get("follow_on_id") != follow_on_id:
            logger.warning("[follow_on] confirm id mismatch loop=%s", loop_id[:16])
            return
        goal_prompt = str(pending.get("goal_prompt") or "").strip()
        handoff_id = str(pending.get("follow_on_id") or "").strip() or None
        self._pending_follow_ons.pop(loop_id, None)
        await self._delete_follow_on_park_rows(loop_id, follow_on_id=handoff_id)
        if not goal_prompt:
            return
        as_mode = str(msg.get("as_mode") or "agent").strip()
        if as_mode not in ("agent", "plan"):
            as_mode = "agent"
        await self._loop_input_dispatcher.enqueue(
            loop_id,
            LoopInputMessage(
                text=goal_prompt,
                client_id=msg.get("client_id"),
                interaction_mode="plan" if as_mode == "plan" else None,
                _approved_plan_path=pending.get("plan_path"),
                _auto_enqueued_exec=True,
                _follow_on_id=handoff_id,
            ),
        )
        logger.info(
            "[follow_on] confirmed continuation goal loop=%s follow_on=%s as_mode=%s",
            loop_id[:16],
            handoff_id,
            as_mode,
        )

    async def _delete_follow_on_park_rows(
        self,
        loop_id: str,
        *,
        follow_on_id: str | None = None,
        keep_follow_on_id: str | None = None,
    ) -> None:
        """Delete sticky durable park rows for a loop (best effort).

        RFC-LOOP-031 D6: park rows survive worker pickup, so every consume /
        supersede path must clear them or a restart resurrects the handoff.
        """
        dispatcher = getattr(self, "_loop_input_dispatcher", None)
        if dispatcher is None:
            return
        if follow_on_id:
            delete = getattr(dispatcher, "delete_parked_follow_on_by_id", None)
            args: tuple[Any, ...] = (loop_id, follow_on_id)
        elif keep_follow_on_id:
            delete = getattr(dispatcher, "delete_other_parked_follow_on", None)
            args = (loop_id, keep_follow_on_id)
        else:
            return
        if not callable(delete):
            return
        try:
            await delete(*args)
        except Exception:
            logger.warning(
                "[follow_on] durable park delete failed loop=%s",
                loop_id[:16],
                exc_info=True,
            )

    async def _void_parked_follow_on(self, loop_id: str, *, reason: str) -> None:
        """Drop the loop's parked (unconfirmed) follow-on handoff.

        An organic user input starting a new goal turn replaces the parked
        continuation — the operator typed instead of confirming — so the
        stale park must never re-surface the follow-up bar. Park rows are
        sticky durable rows replayed on restart, so void them at the durable
        layer too — including rows that have not reached the registry yet
        (RFC-LOOP-031 D6).
        """
        parked = self._pending_follow_ons.pop(loop_id, None)
        dispatcher = getattr(self, "_loop_input_dispatcher", None)
        delete_parked = getattr(dispatcher, "delete_parked_follow_on", None)
        if callable(delete_parked):
            try:
                await delete_parked(loop_id)
            except Exception:
                logger.warning(
                    "[follow_on] durable park void failed loop=%s",
                    loop_id[:16],
                    exc_info=True,
                )
        if parked is None:
            return
        logger.info(
            "[follow_on] voided superseded park loop=%s follow_on=%s reason=%s",
            loop_id[:16],
            str(parked.get("follow_on_id") or "?"),
            reason,
        )

    async def _convert_orphan_clarification_answer(
        self,
        loop_id: str,
        *,
        answer_text: str,
        answer_list: list[str] | None,
    ) -> dict[str, Any] | None:
        """Convert an orphaned clarification answer to a continuation.

        An answer is orphaned when the loop's last goal boundary is not parked
        ``awaiting_clarification`` — the ask was consumed (auto-answered) or
        the goal completed underneath it (bf99 incident: the operator
        answered a card whose pending clarification had already been
        auto-answered; the answer then degraded to a bare goal text with no
        original request in context and the same question was re-asked).

        Instead, seed a continuation goal through the same envelope the
        unified follow-on consumer uses: ``goal_prompt`` = origin goal text
        (last boundary) + an embedded answers block, ``follow_on_id`` =
        ``fol_clar_*`` derived deterministically from the loop + answers so a
        duplicate submission is dropped (a prior continuation turn commits a
        boundary carrying the same id).

        Returns the rewritten input (``text`` / ``follow_on_id``), or ``None``
        when the loop is parked (in-place resume, unchanged path).
        """
        card_manager = getattr(self, "_card_manager", None)
        if card_manager is None:
            return None
        try:
            ledger = await card_manager.ensure_for_loop(loop_id)
            boundaries = ledger.boundaries
        except Exception:
            logger.warning(
                "[clar-orphan] failed to read goal boundaries loop=%s",
                loop_id[:16],
                exc_info=True,
            )
            return None
        if not boundaries:
            # No boundary yet: the first goal is still running and the
            # in-place resume owns the answer.
            return None
        last = boundaries[-1]
        last_data = last.data if isinstance(last.data, dict) else {}
        if str(last_data.get("status") or "") == "awaiting_clarification":
            return None
        origin_goal_text = str(last_data.get("goal_text") or "").strip()
        answers = [str(a).strip() for a in (answer_list or []) if str(a).strip()]
        if not answers and answer_text.strip():
            answers = [answer_text.strip()]
        if not answers:
            return None
        answers_blob = "\n".join(answers)
        digest = hashlib.sha256(f"{loop_id}:{answers_blob}".encode()).hexdigest()
        handoff_id = f"fol_clar_{digest[:12]}"
        for boundary in boundaries:
            b_data = boundary.data if isinstance(boundary.data, dict) else {}
            if str(b_data.get("follow_on_id") or "") == handoff_id:
                logger.warning(
                    "[clar-orphan] duplicate clarification answer dropped loop=%s "
                    "follow_on=%s (continuation already committed)",
                    loop_id[:16],
                    handoff_id,
                )
                return {"duplicate": True}
        if not origin_goal_text:
            # No origin text on the boundary: keep the in-place path — the
            # seeded continuation needs the original request to be useful.
            logger.warning(
                "[clar-orphan] last boundary carries no goal text loop=%s; "
                "leaving the answer on the in-place path",
                loop_id[:16],
            )
            return None
        prompt = (
            f"{origin_goal_text}\n\n"
            "Clarification answers received from the operator (the original ask "
            "was already resolved by the time the answer arrived; these are the "
            "operator's decisions — apply them, do not re-ask):\n"
            + "\n".join(f"- {answer}" for answer in answers)
        )
        logger.info(
            "[clar-orphan] converting orphaned clarification answer to "
            "continuation goal loop=%s follow_on=%s origin_boundary_seq=%d",
            loop_id[:16],
            handoff_id,
            last.seq,
        )
        return {"text": prompt, "follow_on_id": handoff_id}

    async def _process_loop_input_message(self, loop_id: str, msg: LoopInputMessage) -> None:
        """Process one loop-scoped message from `LoopInputDispatcher`.

        Supported `type` values for user turns: `input` (normalized queue
        message from `loop_input` RPC) or `loop_input` (wire-shaped dict with
        `content`). Other types are ignored with a warning except `command`,
        `command_request`, and the follow-on handoff signals (`follow_on_park`,
        `follow_on_confirm`, `follow_on_dismiss`), which never start a turn.
        """
        from soothe_daemon.runtime.loop_dispatcher import bind_execution_thread_for_loop

        # Set logging context for full loop_id and client_id in daemon.log
        set_loop_id(loop_id)
        client_id = msg.client_id
        if client_id:
            set_client_id(str(client_id))

        msg_type = msg.type
        # Follow-on handoff signals are control-plane: no checkpoint binding,
        # no running broadcast, no turn. Handle before any of those run.
        if msg_type in ("follow_on_park", "follow_on_confirm", "follow_on_dismiss"):
            await self._handle_follow_on_signal(loop_id, msg_type, msg.to_wire_dict())
            return
        try:
            checkpoint_thread_id = await bind_execution_thread_for_loop(self, loop_id)
        except Exception as exc:
            logger.warning(
                "Failed to bind LangGraph checkpoint for loop %s: %s",
                loop_id,
                exc,
            )
            if client_id:
                await self._send_client_message(
                    client_id,
                    {"type": "error", "code": "LOOP_CONTEXT", "message": str(exc)},
                )
            return

        # Emit running status early so client doesn't timeout waiting for query start.
        # Omit turn_id here: admit has not reserved the next generation yet, so
        # stamping the prior generation would poison the client's expected_turn_id.
        # run_query emits the authoritative running frame after admit.
        if self._query_engine is not None:
            # IG-807: restore the persisted outbound seq before the turn's
            # first frame so the seq namespace does not rewind after a restart.
            with contextlib.suppress(Exception):
                await self._query_engine.hydrate_loop_seq(loop_id)
            self._query_engine.mark_loop_turn_starting(loop_id)
            await self._broadcast(
                self._query_engine._loop_scoped_client_message(
                    loop_id,
                    {"type": "status", "state": "running"},
                    turn_generation=0,
                )
            )
        else:
            await self._broadcast({"type": "status", "state": "running", "loop_id": loop_id})

        try:
            if msg_type == "command":
                cmd = msg.cmd or ""
                if cmd in ("/exit", "/quit"):
                    logger.warning(
                        "Received %s in loop worker — should be handled in MessageRouter",
                        cmd,
                    )
                    return
                if cmd.strip().lower() == "/cancel":
                    if self._query_engine is not None:
                        await self._query_engine.cancel_loop(loop_id)
                    return
                logger.warning("Received legacy 'command' message in loop worker — ignoring")
                return
            if msg_type == "command_request":
                req = msg.to_wire_dict()
                req.setdefault("loop_id", loop_id)
                await self._handle_command_request(req)
                return
            if msg_type not in ("input", "loop_input"):
                logger.warning(
                    "Loop worker ignoring unsupported queue message type=%r loop_id=%s",
                    msg_type,
                    loop_id if loop_id else "?",
                )
                return

            if msg_type == "loop_input":
                prompt_text = _coerce_loop_input_text(msg.content)
                if prompt_text is None:
                    logger.warning(
                        "Loop worker loop_input missing usable content loop_id=%s",
                        loop_id if loop_id else "?",
                    )
                    return
            else:
                raw_text = msg.text
                if not isinstance(raw_text, str):
                    logger.warning(
                        "Loop worker input missing str text loop_id=%s",
                        loop_id if loop_id else "?",
                    )
                    return
                prompt_text = raw_text

            if self._query_engine is not None:
                qo = _queue_options_from_daemon_message(msg.to_wire_dict())
                model_params = qo["model_params"]
                model_kw = qo["model"]
                intent_hint = qo["intent_hint"]
                raw_att = msg.attachments
                attachments = raw_att if isinstance(raw_att, list) and raw_att else None
                prompt_for_query = prompt_text
                clarification_answer = bool(qo.get("clarification_answer", False))
                clarification_answers = qo.get("clarification_answers")
                follow_on_id = qo.get("follow_on_id")
                if clarification_answer:
                    # IG-812: an answer for a goal that is not parked
                    # `awaiting_clarification` is orphaned — convert it to a
                    # seeded continuation goal instead of letting it degrade
                    # to a bare goal text (empty original request in context).
                    orphan = await self._convert_orphan_clarification_answer(
                        loop_id,
                        answer_text=prompt_text,
                        answer_list=clarification_answers,
                    )
                    if orphan is None:
                        pass  # parked (or unreadable): in-place resume path
                    elif orphan.get("duplicate"):
                        return
                    else:
                        prompt_for_query = str(orphan["text"])
                        clarification_answer = False
                        clarification_answers = None
                        follow_on_id = orphan["follow_on_id"]
                # An organic input starts a new goal turn and supersedes the
                # parked (unconfirmed) handoff. Exclude enqueue-originated
                # inputs (follow-on confirms / fol_clar conversions carry
                # follow_on_id or _auto_enqueued_exec), in-place clarification
                # answers, and synthetic auto-resume turns (resume_interrupted)
                # — none of those are an operator starting a new goal.
                auto_enqueued = bool(qo.get("auto_enqueued_exec", False)) or bool(
                    msg._auto_enqueued_exec
                )
                resume_interrupted = bool(qo.get("resume_interrupted", False))
                if (
                    not clarification_answer
                    and not follow_on_id
                    and not auto_enqueued
                    and not resume_interrupted
                ):
                    await self._void_parked_follow_on(loop_id, reason="organic input")
                await self._query_engine.run_query(
                    prompt_for_query,
                    loop_id=loop_id,
                    preferred_subagent=qo["preferred_subagent"],
                    intake_scope=qo.get("intake_scope"),
                    client_id=client_id,
                    model=model_kw,
                    model_params=model_params,
                    router_profile=qo.get("router_profile"),
                    attachments=attachments,
                    checkpoint_thread_id=checkpoint_thread_id,
                    intent_hint=intent_hint,
                    response_schema=qo.get("response_schema"),
                    response_schema_name=qo.get("response_schema_name"),
                    response_schema_strict=qo.get("response_schema_strict"),
                    clarification_mode=qo.get("clarification_mode"),
                    interaction_mode=qo.get("interaction_mode"),
                    clarification_answer=clarification_answer,
                    clarification_answers=clarification_answers,
                    resume_interrupted=bool(qo.get("resume_interrupted", False)),
                    approved_plan_path=qo.get("approved_plan_path"),
                    autopilot_rail_id=qo.get("autopilot_rail_id"),
                    cron_job_id=qo.get("cron_job_id"),
                    follow_on_id=follow_on_id,
                )
        except Exception:
            logger.exception("Daemon loop input handler error")
            lid = str(loop_id or "").strip()
            if lid and self._query_engine is not None:
                qe = self._query_engine
                # Prefer the in-flight broadcast generation; fall back to the
                # lasting admit counter. Pre-admit failures omit turn_id (gen=0).
                active = qe._broadcast_turn_generation.get(lid)
                admitted = qe._loop_turn_generation.get(lid)
                turn_generation = int(active or admitted or 0)
                await self._broadcast(
                    qe._loop_scoped_client_message(
                        lid,
                        {
                            "type": "event",
                            "namespace": [],
                            "mode": "custom",
                            "data": {"type": ERROR, "error": "Daemon failed to process input"},
                        },
                        turn_generation=turn_generation,
                    )
                )
                await self._broadcast(
                    qe._loop_scoped_client_message(
                        lid,
                        {"type": "status", "state": "idle"},
                        turn_generation=turn_generation,
                    )
                )
        finally:
            # The early `running` broadcast armed `_loops_turn_starting` for
            # this turn; every path that returns before `run_query` (bind
            # issues, unsupported message type, missing content, handler
            # errors) must drop it or a later idle `/cancel` arms
            # `_pending_cancels` against the *next* real turn.
            if self._query_engine is not None:
                self._query_engine.clear_loop_turn_starting(loop_id)
