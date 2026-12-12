"""Agent execution, message routing, queue processing, shell commands, and daemon events mixin."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time
import webbrowser
from contextlib import suppress
from typing import Any

from textual.app import ScreenStackError
from textual.containers import VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.style import Style as TStyle

from soothe_cli._cli_context import CLIContext
from soothe_cli.cli.execution.daemon_errors import (
    friendly_daemon_connection_error,
    is_attach_idle_timeout,
    is_daemon_connection_error,
)
from soothe_cli.cli.execution.daemon_errors import (
    friendly_daemon_execution_error as _friendly_agent_execution_error,
)
from soothe_cli.display import theme
from soothe_cli.display.shell_color import shell_subprocess_env, wrap_shell_command_for_color
from soothe_cli.runtime.state.session_stats import SessionStats
from soothe_cli.tui.app._clarification import clarification_wire_content
from soothe_cli.tui.app._entrypoints import _COMMAND_URLS
from soothe_cli.tui.app._model_params import _extract_model_params_flag
from soothe_cli.tui.app._types import (
    DeferredAction,
    InputMode,
    QueuedMessage,
)
from soothe_cli.tui.hitl_vocabulary import APPROVE_LABEL, ORIGIN_PLAN_MODE_REVIEW
from soothe_cli.tui.widgets.chat_input import ChatInput
from soothe_cli.tui.widgets.messages import (
    AppMessage,
    AssistantMessage,
    ErrorMessage,
    StructuredAskUserWidget,
    UserMessage,
)
from soothe_cli.tui.widgets.welcome import WelcomeBanner

_monotonic = time.monotonic

logger = logging.getLogger(__name__)

_DEFERRED_CLARIFICATION_POLL_S = 0.25
"""Idle-poll interval for re-submitting a clarification decision."""

_DEFERRED_CLARIFICATION_TIMEOUT_S = 180.0
"""Upper bound before a queued decision is handed back to the operator."""


class _ExecutionMixin:
    """Agent execution, message routing, queue, shell commands, and daemon events."""

    async def _process_message(
        self,
        value: str,
        mode: InputMode,
        *,
        from_queue: bool = False,
    ) -> None:
        """Route a message to the appropriate handler based on mode.

        Args:
            value: The message text to process.
            mode: The input mode that determines message routing.
            from_queue: Whether the message came from the local goal queue.
        """
        if mode == "shell":
            await self._handle_shell_command(value.removeprefix("!"))
        elif mode == "command":
            await self._handle_command(value)
        elif mode == "normal":
            await self._handle_user_message(value, from_queue=from_queue)
        else:
            logger.warning("Unrecognized input mode %r, treating as normal", mode)
            await self._handle_user_message(value)

    def _has_initial_submission(self) -> bool:
        """Return whether startup should auto-submit a prompt or skill."""
        return self._initial_skill is not None or bool(
            self._initial_prompt and self._initial_prompt.strip()
        )

    def _schedule_initial_submission(self) -> bool:
        """Schedule the startup prompt or skill after the next refresh.

        Returns:
        `True` when a startup submission was queued, `False` otherwise.
        """
        if not self._has_initial_submission():
            return False
        self.call_after_refresh(lambda: asyncio.create_task(self._submit_initial_submission()))
        return True

    async def _submit_initial_submission(self) -> None:
        """Submit the startup prompt or skill after the UI is ready."""
        try:
            if self._initial_skill is not None:
                if self._daemon_session is not None:
                    cmd = f"/skill:{self._initial_skill}"
                    rest = (self._initial_prompt or "").strip()
                    if rest:
                        cmd = f"{cmd} {rest}"
                    await self._invoke_skill_daemon(
                        cmd, self._initial_skill, self._initial_prompt or ""
                    )
                else:
                    await self._mount_message(
                        AppMessage("Skills require a daemon connection. Connect to a daemon first.")
                    )
                return
            if self._initial_prompt and self._initial_prompt.strip():
                await self._handle_user_message(self._initial_prompt)
        except Exception:
            logger.exception("Unhandled error during initial submission")
            with suppress(Exception):
                await self._mount_message(
                    ErrorMessage(
                        "Failed to submit startup prompt. Try running the command manually in the session."
                    )
                )

    def _can_bypass_queue(self, value: str) -> bool:
        """Check if a slash command can skip the message queue.

        Args:
        value: The lowered, stripped command string (e.g. `/model`).

        Returns:
        `True` if the command should bypass the busy-state queue.
        """
        from soothe_cli.commands.command_registry import (
            BYPASS_WHEN_CONNECTING,
            IMMEDIATE_UI,
            SIDE_EFFECT_FREE,
        )

        cmd = value.split(maxsplit=1)[0] if value else ""
        if cmd in BYPASS_WHEN_CONNECTING:
            return self._connecting and not (self._agent_running or self._shell_running)
        if cmd in IMMEDIATE_UI:
            # Only bare form (no args) bypasses — /model opens selector,
            # /model <name> does a direct switch that shouldn't race with agent.
            return value == cmd
        return cmd in SIDE_EFFECT_FREE

    async def on_chat_input_submitted(self, event: ChatInput.Submitted) -> None:
        """Handle submitted input from ChatInput widget."""
        value = event.value
        mode: InputMode = event.mode  # type: ignore[assignment]  # Textual event mode is str at type level but InputMode at runtime

        # /quit, /q, /exit, and bare exit/quit always execute immediately,
        # even mid-loop-switch or while the agent is busy.
        from soothe_cli.commands.command_registry import (
            ALWAYS_IMMEDIATE,
            BARE_COMMAND_ALIASES,
            BARE_QUIT_WORDS,
        )

        stripped = value.lower().strip()
        if mode == "command" and stripped in ALWAYS_IMMEDIATE:
            self._detach_or_exit()
            return
        if mode == "normal" and stripped in BARE_QUIT_WORDS:
            self._detach_or_exit()
            return

        # Rewrite bare plain-text aliases (e.g. ``clear`` -> ``/clear``) to the
        # canonical slash command and route as a command so the same queueing
        # and loop-switch guards apply. Only exact single-word normal-mode
        # input is rewritten so multi-word turns are never hijacked.
        if mode == "normal" and stripped in BARE_COMMAND_ALIASES:
            value = BARE_COMMAND_ALIASES[stripped]
            mode = "command"

        # Prevent message handling while a loop switch is in-flight.
        if self._loop_switching:
            self.notify(
                "Loop switch in progress. Please wait.",
                severity="warning",
                timeout=3,
            )
            return

        # If agent/shell is running or server is still starting up, enqueue
        # instead of processing. Messages queued during connection are drained
        # once the server is ready.
        if self._agent_running or self._shell_running or self._connecting:
            if mode == "command" and self._can_bypass_queue(value.lower().strip()):
                await self._process_message(value, mode)
                return
            self._pending_messages.append(QueuedMessage(text=value, mode=mode))
            self._refresh_queued_goal_tips()
            return

        await self._process_message(value, mode)

    def on_chat_input_mode_changed(self, event: ChatInput.ModeChanged) -> None:
        """Update status bar when input mode changes."""
        if self._status_bar:
            self._status_bar.set_mode(event.mode)

    async def on_structured_ask_user_widget_submitted(
        self,
        event: StructuredAskUserWidget.Submitted,
    ) -> None:
        """Forward a clarification answer to the daemon and refresh the step card.

        Unified handler for all origins (execute, plan_mode_review,
        tool_approval). The inline widget collects per-question answers;
        here we render them on the matching step card and trigger the
        standard turn pipeline with the answer text.
        ``execute_task_textual`` reads ``adapter._clarification_pending``
        and attaches ``clarification_answer=True`` to the wire so the daemon
        resumes the suspended loop graph rather than starting a new turn.
        """
        event.stop()
        card_questions = [
            q.get("question", str(q)) if isinstance(q, dict) else str(q) for q in event.questions
        ]
        await self._handle_clarification_submitted(
            step_id=event.step_id,
            questions=card_questions,
            answers=list(event.answers),
            origin_node=getattr(event, "origin_node", "") or "",
            source=getattr(event, "source", "human") or "human",
            widget=getattr(event, "widget", None),
        )

    async def on_structured_ask_user_widget_auto_confirm_expired(
        self,
        event: StructuredAskUserWidget.AutoConfirmExpired,
    ) -> None:
        """Confirm window expired: apply the untouched veritas proposal.

        Finalizes through the normal ``Submitted`` path so the resume turn is
        byte-identical to a human submission. If a resume turn is still in
        flight the card re-arms for a second instead of losing the answer.
        """
        event.stop()
        widget = event.widget
        if getattr(self, "_agent_running", False):
            widget.rearm_confirm_timer(1.0)
            return
        widget._finalize()  # noqa: SLF001  # posts Submitted → handler above

    async def _handle_clarification_submitted(
        self,
        *,
        step_id: str,
        questions: list,
        answers: list[str],
        origin_node: str = "",
        source: str = "human",
        widget: Any = None,  # noqa: ANN401
    ) -> None:
        """Forward clarification answers to the daemon so the loop graph resumes."""
        adapter = self._ui_adapter
        if adapter is None:
            return
        # One answer in flight at a time: a second decision during the resume
        # turn would start a second agent worker and overwrite the answer list.
        # Queue the decision instead of dropping it — the watcher below
        # re-submits it as soon as the turn goes idle, so an Approve clicked
        # while the previous turn is still streaming is never silently lost
        # (the card stays in its finalized state showing what was decided).
        if getattr(self, "_agent_running", False):
            self._defer_clarification_submission(
                step_id=step_id,
                questions=list(questions),
                answers=list(answers),
                origin_node=origin_node,
                source=source,
                widget=widget,
            )
            self.notify(
                "Answer queued — it will be sent when the current turn finishes.",
                severity="information",
                timeout=3,
            )
            return

        # Render answers on the corresponding step card so the user sees
        # confirmation in-place. ``set_clarification_details`` handles styling
        # and the detail-area layout.
        step_widget = adapter._current_step_messages.get(step_id)
        if step_widget is not None:
            try:
                step_widget.set_clarification_details(
                    questions=list(questions),
                    answers=list(answers),
                    source=source,
                    confidence=None,
                )
            except Exception:  # noqa: BLE001
                logger.debug("Failed to render clarification answers on step card", exc_info=True)

        # Mark the submitted widget so a late re-emit deduplicates against it
        # instead of mounting a second card. The widget stays mounted (disabled).
        submitted_widget = adapter._clarification_input_by_step.get(step_id)
        if submitted_widget is not None:
            submitted_widget._submitted = True  # noqa: SLF001
            submitted_widget.add_class("is-submitted")

        # IG-796: relocate the decided card from the approval dock into
        # the transcript — the answered card becomes the permanent record
        # (per-tool decision rows, identical to reconnect hydration). The
        # dock itself is transient and never flushed by messages. This runs
        # before the non_empty guard so an abandoned card (no answers sent)
        # also lands in the transcript as a dismissal record.
        dock = getattr(adapter, "_approval_dock", None)
        if dock is not None and submitted_widget is not None:
            try:
                await dock.pop_card(submitted_widget)
                mount_result = adapter._mount_message(submitted_widget)
                if mount_result is not None:
                    await mount_result
            except Exception:  # noqa: BLE001
                logger.debug(
                    "Failed to relocate submitted approval card to transcript",
                    exc_info=True,
                )

        # A stale empty remount (resume re-emit) can leave a duplicate card.
        # Disarm only true duplicates — same origin and same question set.
        # Never touch other steps' live approvals: with parallel steps each
        # card is an independent decision the user still has to make, and
        # disarming them here silently killed the second approval.
        submitted_key = (
            origin_node,
            tuple(str(q) for q in questions),
        )
        for sid, other in list(adapter._clarification_input_by_step.items()):
            if sid == step_id:
                continue
            try:
                other_key = (
                    str(getattr(other, "_origin_node", "") or ""),
                    tuple(
                        q.get("question", str(q)) if isinstance(q, dict) else str(q)
                        for q in getattr(other, "_questions", []) or []
                    ),
                )
                if other_key != submitted_key:
                    continue
                other._submitted = True  # noqa: SLF001
                other.add_class("is-submitted")
                # Disable submit/abandon buttons and any active inputs.
                for btn in (other._submit_btn, other._abandon_btn):  # noqa: SLF001
                    if btn is not None:
                        btn.disabled = True
                for inp in (other._custom_input, other._comment_input):  # noqa: SLF001
                    if inp is not None:
                        inp.disabled = True
                for inp in other._degraded_inputs or []:  # noqa: SLF001
                    inp.disabled = True
            except Exception:  # noqa: BLE001
                logger.debug("Failed to disarm leftover clarification widget", exc_info=True)

        non_empty = [a for a in answers if a.strip()]
        if not non_empty:
            # An abandoned card sends no answer. Leaving the pending flag set
            # would tag the next ordinary goal as a resume for the still-parked
            # approval; keep it only while the dock has another card awaiting
            # a decision.
            if not (dock is not None and bool(getattr(dock, "has_pending", False))):
                adapter._clarification_pending = False
                adapter._clarification_answers_pending = None
            # No resume turn is sent for an abandoned card, so the next
            # waiting card can become head immediately.
            if dock is not None:
                await dock.promote_next()
            return

        # Show immediate feedback on the thinking row while the answer is
        # sent to the daemon and the graph resumes. This must run *before*
        # the plan-approval mode resolution (a one-shot daemon config RPC
        # that can take up to 5 s) so the user sees "Submitting" activity the
        # instant they click a plan-review action — otherwise the row stays blank
        # during the config fetch. The stream-driven spinner is suppressed
        # while ``_clarification_pending`` is True, so without this the user
        # gets no signal that their answer was received. The stream will
        # replace this with a real phase label once events arrive.
        from soothe_cli.display.spinner_labels import SPINNER_LABEL_SUBMITTING

        await self._set_spinner(SPINNER_LABEL_SUBMITTING)

        # When a plan is approved for execution, switch composer mode to the
        # daemon's configured default clarification mode so a subsequent manual
        # turn uses the operator's preferred routing. The daemon also
        # auto-enqueues the exec goal carrying the approved plan (Bug #3 fix);
        # this composer flip just aligns the badge for the user's next manual
        # input and is not the execution mechanism.
        first_answer = str(non_empty[0]).strip()
        if origin_node == ORIGIN_PLAN_MODE_REVIEW and first_answer == APPROVE_LABEL:
            mode = await self._resolve_default_clarification_mode()
            self._composer_mode = mode
            if self._status_bar is not None:
                self._status_bar.set_clarification_mode(mode)
            self.notify(
                "Plan approved — the execution goal follows in agent mode.",
                severity="information",
                timeout=4,
            )

        # Send the answers as a structured list so the daemon resumes the
        # graph with one answer per question instead of broadcasting a single
        # concatenated string. ``content`` carries a human-readable summary
        # for clients that look at it; the authoritative payload is the
        # ``clarification_answers`` wire field.
        payload_text = clarification_wire_content(list(answers), origin_node=origin_node)
        adapter._clarification_answers_pending = list(answers)
        # Always resume clarification from a widget submit — even if a prior
        # clarification_answered cleared ``_clarification_pending`` (empty
        # remount / race). Without this, the action is treated as a new goal.
        adapter._clarification_pending = True

        # Hand off to the standard turn pipeline. ``execute_task_textual``
        # snapshots ``adapter._clarification_pending`` and sets the wire
        # ``clarification_answer`` flag plus the ``clarification_answers``
        # list, then clears the persisted flag so a follow-up turn is treated
        # as a new goal.
        #
        # Use ``_send_to_agent`` (not a direct ``await _run_agent_task``) so the
        # resumed turn runs in a Textual worker. Awaiting the task inline blocks
        # the message handler — and therefore the event loop — until the loop
        # next pauses, which freezes scrolling and chat-input focus.
        await self._send_to_agent(payload_text)

        # Return focus to the chat input so the user can type immediately.
        with suppress(Exception):
            self.focus_primary_input()

    def _defer_clarification_submission(self, **payload: Any) -> None:
        """Queue a decision submitted while a turn is still running.

        A second answer in flight would start a second agent worker and
        overwrite the pending answer list, so the decision waits here and a
        watcher re-submits it as soon as the turn goes idle. The card is left
        in its finalized state (the operator sees what they decided); it is
        only re-armed if the queue can never be flushed.
        """
        queue: list[dict[str, Any]] = self.__dict__.setdefault(
            "_deferred_clarification_submissions", []
        )
        queue.append(payload)
        if self.__dict__.get("_deferred_clarification_flush_task") is None:
            self.__dict__["_deferred_clarification_flush_task"] = asyncio.ensure_future(
                self._flush_deferred_clarification_submissions()
            )

    async def _flush_deferred_clarification_submissions(self) -> None:
        """Re-submit queued clarification decisions once the turn is idle."""
        deadline = _monotonic() + _DEFERRED_CLARIFICATION_TIMEOUT_S
        try:
            while True:
                await asyncio.sleep(_DEFERRED_CLARIFICATION_POLL_S)
                queue: list[dict[str, Any]] = (
                    self.__dict__.get("_deferred_clarification_submissions") or []
                )
                if not queue:
                    return
                busy = getattr(self, "_agent_running", False) or getattr(
                    self, "_loop_switching", False
                )
                if busy:
                    if _monotonic() < deadline:
                        continue
                    # The turn never went idle — hand the decision back to the
                    # operator instead of silently dropping it.
                    self.__dict__["_deferred_clarification_submissions"] = []
                    for payload in queue:
                        rearm = getattr(payload.get("widget"), "rearm_submission", None)
                        if rearm is not None:
                            with suppress(Exception):
                                rearm()
                    self.notify(
                        "A queued approval was never sent — decide again.",
                        severity="warning",
                        timeout=5,
                    )
                    return
                payload = queue.pop(0)
                try:
                    await self._handle_clarification_submitted(**payload)
                except Exception:  # noqa: BLE001
                    logger.exception("Deferred clarification submission failed")
        finally:
            self.__dict__["_deferred_clarification_flush_task"] = None

    async def _resolve_default_clarification_mode(self) -> str:
        """Fetch the daemon's default clarification mode for plan approval.

        Reads `agent.clarification.default_mode` from the daemon config via
        a one-shot WebSocket RPC. Falls back to `"auto"` when the daemon is
        unreachable or the section is missing. `manual` is a valid composer
        mode and is returned as-is.
        """
        from soothe_cli.tui.composer_mode import normalize_composer_mode

        try:
            from soothe_client import (
                connected_websocket,
                fetch_config_section,
                websocket_url_from_config,
            )

            ws_url = websocket_url_from_config(self._daemon_config)

            async def _fetch() -> str:
                async with connected_websocket(ws_url, timeout=5.0) as client:
                    agent_section = await fetch_config_section(client, "agent", timeout=5.0)
                    clarification = agent_section.get("clarification") or {}
                    default_mode = clarification.get("default_mode")
                    return normalize_composer_mode(default_mode)

            return await _fetch()
        except Exception:  # noqa: BLE001
            logger.debug(
                "Could not fetch default clarification mode from daemon; falling back to auto",
                exc_info=True,
            )
            return normalize_composer_mode(None)

    async def _seed_composer_mode_from_daemon(self) -> None:
        """Seed the composer mode from the daemon's configured default.

        When the operator did not pass `--mode` explicitly, the TUI badge
        reflects `agent.clarification.default_mode` from the daemon config
        rather than a hard-coded `auto`. `manual` is a valid composer mode
        and is applied as-is. This runs once after the
        daemon is ready so subsequent turns send the correct
        `clarification_mode` wire field.

        When `--mode` was passed, `CLIConfig.clarification_mode` is set
        and we keep that choice instead.
        """
        cli_mode = getattr(self._daemon_config, "clarification_mode", None)
        if cli_mode is not None:
            # Explicit --mode wins; badge already seeded in on_mount.
            return
        try:
            mode = await self._resolve_default_clarification_mode()
        except Exception:  # noqa: BLE001
            logger.debug(
                "Could not seed composer mode from daemon; keeping current",
                exc_info=True,
            )
            return
        if mode == getattr(self, "_composer_mode", None):
            return
        self._composer_mode = mode
        if self._status_bar is not None:
            self._status_bar.set_clarification_mode(mode)

    async def _handle_shell_command(self, command: str) -> None:
        """Handle a shell command (! prefix).

        Thin dispatcher that mounts the user message and spawns a worker
        so the event loop stays free for key events (Esc/Ctrl+C).

        Args:
        command: The shell command to execute.
        """
        await self._mount_message(UserMessage(f"!{command}"))
        self._shell_running = True

        if self._chat_input:
            self._chat_input.set_cursor_active(active=False)

        self._shell_worker = self.run_worker(
            self._run_shell_task(command),
            exclusive=False,
        )

    async def _run_shell_task(self, command: str) -> None:
        """Run a shell command in a background worker.

        This mirrors `_run_agent_task`: running in a worker keeps the event
        loop free so Esc/Ctrl+C can cancel the worker -> raise
        `CancelledError` -> kill the process.

        Args:
        command: The shell command to execute.

        Raises:
        CancelledError: If the command is interrupted by the user.
        """
        try:
            proc = await asyncio.create_subprocess_shell(
                wrap_shell_command_for_color(command),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._cwd,
                env=shell_subprocess_env(),
                start_new_session=(sys.platform != "win32"),
            )
            self._shell_process = proc

            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=60)
            except TimeoutError:
                await self._kill_shell_process()
                await self._mount_message(ErrorMessage("Command timed out (60s limit)"))
                return
            except asyncio.CancelledError:
                await self._kill_shell_process()
                raise

            output = (stdout_bytes or b"").decode(errors="replace").strip()
            stderr_text = (stderr_bytes or b"").decode(errors="replace").strip()
            if stderr_text:
                output += f"\n[stderr]\n{stderr_text}"

            if output:
                msg = AssistantMessage(output, render_markdown=False, render_ansi=True)
                await self._mount_message(msg)
                await msg.write_initial_content()
            else:
                await self._mount_message(AppMessage("Command completed (no output)"))

            if proc.returncode and proc.returncode != 0:
                await self._mount_message(ErrorMessage(f"Exit code: {proc.returncode}"))

            # Anchor to bottom so shell output stays visible
            with suppress(NoMatches, ScreenStackError):
                self.query_one("#chat", VerticalScroll).anchor()

        except OSError as e:
            logger.exception("Failed to execute shell command: %s", command)
            err_msg = f"Failed to run command: {e}"
            await self._mount_message(ErrorMessage(err_msg))
        finally:
            await self._cleanup_shell_task()

    async def _cleanup_shell_task(self) -> None:
        """Clean up after shell command task completes or is cancelled."""
        was_interrupted = self._shell_process is not None and (
            self._shell_worker is not None and self._shell_worker.is_cancelled
        )
        self._shell_process = None
        self._shell_running = False
        self._shell_worker = None

        # Restore input focus first so the user can type immediately.
        if self._chat_input:
            self._chat_input.set_cursor_active(active=True)

        if was_interrupted:
            await self._mount_message(AppMessage("Command interrupted"))
        try:
            await self._maybe_drain_deferred()
        except Exception:
            logger.exception("Failed to drain deferred actions during shell cleanup")
            with suppress(Exception):
                await self._mount_message(
                    ErrorMessage(
                        "A deferred action failed after task completion. You may need to retry the operation."
                    )
                )
        await self._process_next_from_queue()

    async def _kill_shell_process(self) -> None:
        """Terminate the running shell command process.

        On POSIX, sends SIGTERM to the entire process group (killing children).
        On Windows, terminates only the root process. No-op if the process has
        already exited. Waits up to 5s for clean shutdown, then escalates
        to SIGKILL.
        """
        proc = self._shell_process
        if proc is None or proc.returncode is not None:
            return

        try:
            if sys.platform != "win32":
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            else:
                proc.terminate()
        except ProcessLookupError:
            return
        except OSError:
            logger.warning("Failed to terminate shell process (pid=%s)", proc.pid, exc_info=True)
            return

        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except TimeoutError:
            logger.warning(
                "Shell process (pid=%s) did not exit after SIGTERM; sending SIGKILL",
                proc.pid,
            )
            with suppress(ProcessLookupError, OSError):
                if sys.platform != "win32":
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            with suppress(ProcessLookupError, OSError):
                await proc.wait()
        except (ProcessLookupError, OSError):
            pass

    async def _open_url_command(self, command: str, cmd: str) -> None:
        """Open a URL in the browser and display a clickable link.

        The browser opens immediately; while another task is running the chat
        output is deferred until that task finishes.

        Args:
            command: The raw command text (displayed as user message).
            cmd: The normalized slash command used to look up the URL.
        """
        url = _COMMAND_URLS[cmd]
        await asyncio.to_thread(webbrowser.open, url)

        async def _mount_output() -> None:
            await self._mount_message(UserMessage(command))
            link = Content.styled(url, TStyle(dim=True, italic=True, link=url))
            await self._mount_message(AppMessage(link))

        if self._agent_running or self._shell_running:
            # Append directly — no dedup; each URL command gets its own output.
            self._deferred_actions.append(DeferredAction(kind="chat_output", execute=_mount_output))
            return

        await _mount_output()

    @staticmethod
    async def _build_loop_status_line(prefix: str, loop_id: str) -> str | Content:
        """Build a status line with the loop id.

        Args:
        prefix: Label before the id (e.g. `'Resumed loop'`).
        loop_id: Loop id.

        Returns:
        Plain status line.
        """
        return f"{prefix}: {loop_id}"

    async def _handle_command(self, command: str) -> None:
        """Handle a slash command.

        Args:
        command: The slash command (including /)
        """
        from soothe_cli.commands.command_router import (
            parse_slash_command,
            validate_command,
        )
        from soothe_cli.commands.slash_commands import COMMANDS as _RFC404_COMMANDS

        # RFC-454 daemon *routing* commands (/deep_research, /plan, /browser_use, …):
        # send the full line as a normal user turn so ``parse_subagent_from_input``
        # strips the slash token and sets preferred_subagent (same as headless CLI).
        full_stripped = command.strip()
        first_word, query = parse_slash_command(full_stripped)
        if first_word:
            entry = _RFC404_COMMANDS.get(first_word)
            if entry and entry.get("location") == "daemon" and entry.get("type") == "routing":
                loop_id = self._session_state.loop_id if self._session_state else None
                ok, err = validate_command(entry, first_word, query, loop_id)
                if not ok:
                    await self._mount_message(UserMessage(command))
                    await self._mount_message(AppMessage(f"Error: {err}"))
                    with suppress(NoMatches, ScreenStackError):
                        self.query_one("#chat", VerticalScroll).anchor()
                    return
                await self._mount_message(UserMessage(command))
                await self._send_to_agent(full_stripped)
                with suppress(NoMatches, ScreenStackError):
                    self.query_one("#chat", VerticalScroll).anchor()
                return

        from soothe_cli.commands.command_registry import resolve_command_head
        from soothe_cli.settings import settings

        cmd = command.lower().strip()
        cmd_head = resolve_command_head(command)

        if cmd_head == "/quit":
            self._detach_or_exit()
        elif cmd == "/help":
            await self._show_help_screen()
        elif cmd == "/paste":
            if self._chat_input is None:
                await self._mount_message(AppMessage("Chat input is not ready."))
            else:
                attached = await self._chat_input.attach_clipboard_images(notify_if_empty=True)
                if attached:
                    self._chat_input.focus_input()

        elif cmd == "/attachments":
            await self._mount_message(UserMessage(command))
            if self._chat_input is None:
                await self._mount_message(AppMessage("Chat input is not ready."))
            else:
                arg = (query or "").strip().lower()
                if arg == "clear":
                    removed = self._chat_input.clear_attachments()
                    summary = (
                        "Input has no attachments."
                        if removed == 0
                        else f"Removed {removed} attachment(s) from the input."
                    )
                    await self._mount_message(AppMessage(summary))
                else:
                    lines = self._chat_input.attachment_summary_lines()
                    if lines:
                        body = (
                            "Media attached to the input:\n"
                            + "\n".join(f"  {line}" for line in lines)
                            + "\n\nDelete the placeholder token in the input, or run "
                            "`/attachments clear` to remove all of them."
                        )
                        await self._mount_message(AppMessage(body))
                    else:
                        await self._mount_message(
                            AppMessage(
                                "Input has no attachments. Paste with Ctrl+V, "
                                "or drop media files into the input."
                            )
                        )

        elif cmd == "/goals":
            await self._mount_message(UserMessage(command))
            await self._show_goal_history()

        elif cmd_head == "/tasks":
            await self._show_tasks_screen()

        elif cmd in {"/changelog", "/docs", "/feedback"}:
            await self._open_url_command(command, cmd)
        elif cmd == "/version":
            await self._mount_message(UserMessage(command))
            from soothe_cli._version import __version__ as cli_version

            await self._mount_message(AppMessage(f"Soothe version: {cli_version}"))
        elif cmd == "/clear":
            self._pending_messages.clear()
            self._refresh_queued_goal_tips()
            await self._clear_messages()
            self._reset_loop_token_usage(None)
            # Clear status message (e.g., "Interrupted" from previous session)
            self._update_status("")
            if self._session_state:
                if self._daemon_session is None:
                    await self._mount_message(
                        AppMessage("Not connected to the daemon; cannot start a new loop.")
                    )
                else:
                    if self._agent_running:
                        await self._interrupt_daemon_agent_turn()
                        worker = self._agent_worker
                        if worker is not None:
                            with suppress(Exception):
                                await asyncio.wait_for(worker.wait(), timeout=5.0)
                        await self._cleanup_agent_task()
                    status_event = await self._daemon_session.new_loop()
                    new_loop_id = (
                        str(status_event.get("loop_id", "")) or self._session_state.reset_loop()
                    )
                    self._session_state.loop_id = new_loop_id
                    self._lc_loop_id = new_loop_id
                    self._reset_loop_token_usage(new_loop_id)
                    try:
                        banner = self.query_one("#welcome-banner", WelcomeBanner)
                        banner.update_loop_id(new_loop_id)
                    except NoMatches:
                        pass
                    self._clear_loop_session_overrides()
                    await self._mount_message(AppMessage(f"Started new loop: {new_loop_id}"))
        elif cmd == "/editor":
            await self.action_open_editor()
        elif cmd == "/resume":
            await self._show_loop_selector()
        elif cmd == "/model-router" or cmd.startswith("/model-router "):
            await self._mount_message(UserMessage(command))
            arg = ""
            if cmd.startswith("/model-router "):
                arg = command.strip()[len("/model-router ") :].strip()
            if not arg:
                await self._show_router_profile_selector()
            elif arg == "--clear":
                self._clear_loop_router_profile_override()
                await self._mount_message(
                    AppMessage("Cleared loop model router; using config active profile.")
                )
            else:
                await self._switch_router_profile(arg)
        elif cmd == "/update":
            await self._handle_update_command()
        elif cmd == "/auto-update":
            await self._handle_auto_update_toggle()
        elif cmd_head == "/context":
            await self._show_context_viewer()
        elif cmd == "/skill-creator" or cmd.startswith("/skill-creator "):
            # Convenience alias for /skill:skill-creator — shorter and
            # discoverable before skill loading completes.
            args = command.strip()[len("/skill-creator") :].strip()
            rewritten = f"/skill:skill-creator {args}" if args else "/skill:skill-creator"
            await self._handle_skill_command(rewritten)
        elif cmd == "/autopilot" or cmd.startswith("/autopilot "):
            # Submit autopilot job via the normal loop submission path (not the
            # autopilot_submit RPC) so the goal runs through StrangeLoop directly.
            # When the first token matches a known builtin rail id, it is used as
            # the autopilot rail: `/autopilot [rail_name] <goal description>`.
            args = command.strip()[len("/autopilot") :].strip()
            if not args:
                await self._mount_message(UserMessage(command))
                await self._mount_message(
                    AppMessage(
                        "Usage: /autopilot [rail_name] <task description>\n"
                        "Example: /autopilot refactor the auth module\n"
                        "Example: /autopilot hotfix fix the login bug"
                    )
                )
                return
            await self._submit_autopilot_job(args)
        elif cmd == "/cron" or cmd.startswith("/cron "):
            args = command.strip()[len("/cron") :].strip()
            if not args:
                await self._mount_message(UserMessage(command))
                await self._mount_message(
                    AppMessage(
                        "Usage: /cron <natural language schedule>\n"
                        "Example: /cron in 1 hour remind me to check the deploy"
                    )
                )
                return
            await self._submit_cron_job(args, slash_input=command)
        elif cmd == "/mcp":
            await self._show_mcp_viewer()
        elif cmd == "/theme":
            await self._show_theme_selector()
        elif cmd == "/notifications":
            await self._show_notification_settings()
        elif cmd == "/model" or cmd.startswith("/model "):
            model_arg = None
            set_default = False
            extra_kwargs: dict[str, Any] | None = None
            if cmd.startswith("/model "):
                raw_arg = command.strip()[len("/model ") :].strip()
                try:
                    raw_arg, extra_kwargs = _extract_model_params_flag(raw_arg)
                except (ValueError, TypeError) as exc:
                    await self._mount_message(UserMessage(command))
                    await self._mount_message(ErrorMessage(str(exc)))
                    return
                if raw_arg.startswith("--default"):
                    set_default = True
                    model_arg = raw_arg[len("--default") :].strip() or None
                else:
                    model_arg = raw_arg or None

            if set_default:
                await self._mount_message(UserMessage(command))
                if extra_kwargs:
                    await self._mount_message(
                        ErrorMessage(
                            "--model-params cannot be used with --default. "
                            "Model params are applied per-session, not "
                            "persisted."
                        )
                    )
                elif model_arg == "--clear":
                    await self._clear_default_model()
                elif model_arg:
                    await self._set_default_model(model_arg)
                else:
                    await self._mount_message(
                        AppMessage(
                            "Usage: /model --default provider:model\n       /model --default --clear"
                        )
                    )
            elif model_arg:
                # Direct switch: /model claude-sonnet-4-5
                await self._mount_message(UserMessage(command))
                await self._switch_model(model_arg, extra_kwargs=extra_kwargs)
            else:
                await self._show_model_selector(extra_kwargs=extra_kwargs)
        elif cmd == "/reload":
            await self._mount_message(UserMessage(command))
            try:
                changes = settings.reload_from_environment()

                from soothe_cli.model_config import clear_caches

                clear_caches()
            except (OSError, ValueError):
                logger.exception("Failed to reload configuration")
                await self._mount_message(
                    AppMessage(
                        "Failed to reload configuration. Check your .env "
                        "file and environment variables for syntax errors, "
                        "then try again."
                    )
                )
                return

            # Reload user themes from cli.yml and re-register with Textual
            theme_reload_ok = True
            try:
                theme.reload_registry()
                self._register_custom_themes()
            except Exception:
                theme_reload_ok = False
                logger.warning("Failed to reload user themes", exc_info=True)

            if changes:
                report = "Configuration reloaded. Changes:\n" + "\n".join(
                    f"  - {change}" for change in changes
                )
            else:
                report = "Configuration reloaded. No changes detected."
            report += "\nModel config caches cleared."
            if theme_reload_ok:
                report += "\nTheme registry reloaded."
            else:
                report += "\nTheme registry reload failed. Check cli.yml for errors."
            await self._mount_message(AppMessage(report))

            if self._daemon_session is not None:
                self.run_worker(
                    self._refresh_daemon_skills_catalog(),
                    exclusive=True,
                    group="daemon-skills-catalog",
                )
        elif cmd.startswith(("/skill:", "/skills:")):
            await self._handle_skill_command(command)
        # -- Hidden debug commands (not in COMMANDS / autocomplete) -----------
        elif cmd == "/debug-error":
            await self._mount_message(
                ErrorMessage(
                    "Server failed to start: RuntimeError: Server process exited with code 3"
                )
            )
        else:
            await self._mount_message(UserMessage(command))
            await self._mount_message(AppMessage(f"Unknown command: {cmd}"))

        # Anchor to bottom so command output stays visible
        with suppress(NoMatches, ScreenStackError):
            self.query_one("#chat", VerticalScroll).anchor()

    async def _handle_skill_command(self, command: str) -> None:
        """Handle a `/skill:<name>` command via daemon RPC.

        Args:
        command: The full command string (e.g., `/skill:web-research find X`).
        """
        from soothe_cli.commands.command_registry import parse_skill_command

        skill_name, args = parse_skill_command(command)
        if not skill_name:
            await self._mount_bare_skill_list(command.strip())
            return
        if self._daemon_session is not None:
            await self._invoke_skill_daemon(command.strip(), skill_name, args)
            return
        # No daemon session available — skills require daemon connection
        await self._mount_message(UserMessage(command.strip()))
        await self._mount_message(
            AppMessage("Skills require a daemon connection. Connect to a daemon first.")
        )

    async def _handle_user_message(self, message: str, *, from_queue: bool = False) -> None:
        """Handle a user message to send to the agent.

        Args:
            message: The user's message.
            from_queue: Whether the message came from the local goal queue.
        """
        # An organic prompt supersedes the parked follow-on handoff (the
        # daemon voids the park when this turn starts) — drop any mounted bar.
        await self._remove_mounted_follow_up_bars(reason="organic input")
        # Mount the user message
        await self._mount_message(UserMessage(message))
        self._update_pinned_goal(message)
        await self._send_to_agent(message, from_queue=from_queue)

    async def _send_to_agent(
        self,
        message: str,
        *,
        skip_daemon_send_turn: bool = False,
        autopilot_rail_id: str | None = None,
        from_queue: bool = False,
        interaction_mode_override: str | None = None,
    ) -> None:
        """Send a message to the agent and start execution.

        This is the low-level send path. It does NOT mount any widget — the
        caller is responsible for mounting the appropriate visual representation
        (e.g., `UserMessage`, `SkillMessage`) before calling this method.

        Args:
        message: The prompt to send to the agent.
        skip_daemon_send_turn: When using a daemon session, only attach to
        the in-flight stream (prompt already queued on the daemon).
        autopilot_rail_id: Optional builtin rail id. When set, the daemon
            binds a ``LoopRailInterpreter`` for this goal via
            ``run_with_progress(autopilot_rail_id=…)``. Used by the
            ``/autopilot [rail_name] <goal>`` slash command.
            from_queue: Whether this prompt is a locally queued goal. Queue
            goals must always issue a real `send_turn`; a lagging daemon
            liveness signal must not turn them into attach-only readers.
            interaction_mode_override: Mode label for an attach-only reader
            (RFC-LOOP-031 D10). The daemon owns the turn's mode, so the sticky
            composer mode would mislabel it.
        """
        # Anchor to bottom so streaming response stays visible
        with suppress(NoMatches, ScreenStackError):
            self.query_one("#chat", VerticalScroll).anchor()

        # Check if agent is available
        if self._runtime_backend_ready() and self._ui_adapter and self._session_state:
            if self._daemon_session is not None:
                try:
                    await self._daemon_session.ensure_connected()
                except (ConnectionError, OSError, TimeoutError) as exc:
                    await self._mount_message(
                        ErrorMessage(
                            f"Daemon connection error. {friendly_daemon_connection_error(exc)}"
                        )
                    )
                    return
                except Exception as exc:
                    logger.warning("Unexpected error connecting to daemon", exc_info=True)
                    await self._mount_message(ErrorMessage(f"Unexpected connection error. {exc}"))
                    return
            self._agent_running = True

            # Stop passive reads so active turn streaming has sole websocket access.
            await self._stop_bg_event_worker(wait_timeout=2.0)

            if self._chat_input:
                self._chat_input.set_cursor_active(active=False)

            generation = self._turn_generation + 1
            self._turn_generation = generation
            self._agent_worker = self.run_worker(
                self._run_agent_task(
                    message,
                    skip_daemon_send_turn=skip_daemon_send_turn,
                    autopilot_rail_id=autopilot_rail_id,
                    from_queue=from_queue,
                    turn_generation=generation,
                    interaction_mode_override=interaction_mode_override,
                ),
                exclusive=False,
            )
        elif self._server_startup_error:
            await self._mount_message(
                ErrorMessage(f"Server failed to start: {self._server_startup_error}")
            )
        else:
            await self._mount_message(AppMessage("Agent not configured for this session."))

    async def _refresh_daemon_epoch(self) -> bool:
        """Re-read the daemon identity; mount a banner on restart detection.

        Returns True when a daemon restart was detected. Unknown epochs (RPC
        failure, older daemon) never count as a restart.
        """
        from soothe_cli.runtime.state.daemon_restart import daemon_epoch, restart_detected

        session = self._daemon_session
        if session is None:
            return False
        info = await session.fetch_daemon_info()
        current = daemon_epoch(info)
        if current is None:
            return False
        previous = getattr(self, "_daemon_epoch", None)
        self._daemon_epoch = current
        if not restart_detected(previous, current):
            return False
        logger.warning("Daemon restart detected (epoch %s → %s)", previous, current)
        # The daemon seq namespace rewound: stale stream-resume cursors would
        # make every future resume report "up to date", so clear them.
        reset_cursor = getattr(session, "reset_stream_seq_tracking", None)
        if callable(reset_cursor):
            with suppress(Exception):
                reset_cursor()
        await self._mount_message(
            AppMessage(
                "Daemon restarted — reattached to loop state. "
                "Queued input was preserved server-side and will resume."
            )
        )
        return True

    def _requeue_message_after_connection_failure(self, message: str) -> bool:
        """Park a user turn locally after a daemon connection failure.

        Reuses the queued-goals machinery (`_pending_messages`), so the message
        stays visible in the queue bar and is sent once the daemon is reachable
        again. Command-shaped input is never re-queued blindly.
        """
        text = message.strip()
        if not text or text.startswith("/"):
            return False
        from soothe_cli.tui.app._types import QueuedMessage

        self._pending_messages.appendleft(QueuedMessage(text=text, mode="normal"))
        self._refresh_queued_goal_tips()
        return True

    async def _replay_missed_stream_frames(self) -> int:
        """Replay daemon-buffered stream frames missed while disconnected.

        Uses the `stream_resume` RPC: the daemon keeps
        a bounded per-loop ring of recent seq-stamped frames; we apply the
        card-bearing ones through the same wire pipeline as live frames. When
        the daemon reports a gap (older frames evicted) we only log — the
        card-ledger reattach replay remains authoritative for the full state.
        Returns the number of card frames applied.
        """
        session = self._daemon_session
        if session is None:
            return 0
        loop_id = str(getattr(self, "_lc_loop_id", "") or "").strip()
        if not loop_id:
            return 0
        cursor_getter = getattr(session, "last_stream_seq", None)
        if not callable(cursor_getter):
            return 0  # older client API without the resume cursor
        result = await session.resume_stream(loop_id, cursor_getter(loop_id))
        if not isinstance(result, dict):
            return 0
        applied = 0
        for frame in result.get("frames") or []:
            if not isinstance(frame, dict):
                continue
            seq = frame.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                note = getattr(session, "_note_stream_seq", None)
                if callable(note):
                    note(loop_id, seq)
            if frame.get("mode") == "custom" and await self._apply_card_wire_frame(
                frame.get("data")
            ):
                applied += 1
        if applied:
            logger.info(
                "Replayed %d buffered stream frame(s) for loop %s after reconnect",
                applied,
                loop_id[:16],
            )
        if result.get("gap"):
            logger.warning(
                "Stream replay gap for loop %s (daemon buffer evicted frames); "
                "card-ledger reattach replay remains authoritative for the span",
                loop_id[:16],
            )
        return applied

    async def _daemon_loop_is_live(self) -> bool:
        """Return True when the subscribed daemon loop has a live runner now.

        Used to attach with `skip_daemon_send_turn` instead of enqueueing a
        duplicate `loop_input` (stale-reader / ghost follow-on goals).

        The active-runner signal (`active_runner`) is authoritative: a loop's
        metadata `status` field can lag `"running"` for up to the 5-minute
        reconciliation window after its runner exits, so status alone produces
        false positives that leave the TUI attached to a phantom follow-on turn
        for minutes. When the daemon exposes `active_runner` we require it;
        only as a fallback for daemons without the field do we fall back to the
        status check, and even then we treat a `None` (unknown) signal as
        not-live to avoid the stale-status hang.
        """
        session = self._daemon_session
        state = self._session_state
        if session is None or state is None:
            return False
        loop_id = str(getattr(state, "loop_id", "") or "").strip()
        if not loop_id:
            return False
        try:
            exec_state = await session.fetch_execution_state(loop_id)
        except Exception:
            logger.debug("live probe via fetch_execution_state failed", exc_info=True)
            return False
        status = str(getattr(exec_state, "status", "") or "").strip().lower()
        if status != "running":
            return False
        active_runner = getattr(exec_state, "active_runner", None)
        if active_runner is True:
            return True
        # ``None`` = daemon older than the field, or probe failed. Only then do
        # we consult the card-ledger live-goal index — and only as a weak hint
        # that still requires status=="running" (already checked above).
        if active_runner is None:
            try:
                history = await session.fetch_loop_history(loop_id)
                if getattr(history, "live_goal_index", None) is not None:
                    return True
            except Exception:
                logger.debug("live probe via fetch_loop_history failed", exc_info=True)
        return False

    async def _run_agent_task(
        self,
        message: str,
        *,
        skip_daemon_send_turn: bool = False,
        autopilot_rail_id: str | None = None,
        from_queue: bool = False,
        turn_generation: int | None = None,
        interaction_mode_override: str | None = None,
    ) -> None:
        """Run the agent task in a background worker.

        This runs in a Textual worker so the main event loop stays responsive.

        Args:
        message: The prompt to send to the agent.
        skip_daemon_send_turn: When `True` with a daemon session, only
        consume the daemon stream (prompt already queued server-side).
        autopilot_rail_id: Optional builtin rail id forwarded to
        ``execute_task_textual`` → ``send_turn`` → ``loop_input`` so the
        daemon binds a ``LoopRailInterpreter`` for this goal.
        from_queue: When `True`, never downgrade this turn to attach-only.
        turn_generation: Token identifying the worker that owns cleanup.
        interaction_mode_override: Mode label for an attach-only reader
            (RFC-LOOP-031 D10); ignored when the turn sends its own `loop_input`.
        """
        # Caller ensures _ui_adapter is set (checked in _handle_user_message)
        if self._ui_adapter is None:
            return
        # Import from submodule so package ``__init__`` does not eagerly load
        # unrelated symbols; ``execute_task_textual`` graph is prewarmed on startup.
        from soothe_cli.tui.composer_mode import resolve_composer_wire_fields
        from soothe_cli.tui.textual_adapter import execute_task_textual

        # Create the stats object up-front and store on the app so
        # exit() can merge it synchronously if the worker is cancelled
        # before this method can return (e.g. Ctrl+D during a pending tool call).
        turn_stats = SessionStats()
        self._inflight_turn_stats = turn_stats
        self._inflight_turn_start = time.monotonic()
        wire = resolve_composer_wire_fields(getattr(self, "_composer_mode", "auto"))
        wire_clar = wire.clarification_mode
        sticky_subagent = wire.preferred_subagent
        wire_interaction = wire.interaction_mode
        try:
            for attempt in (1, 2):
                try:
                    attach_only = skip_daemon_send_turn
                    sending_answer = bool(
                        getattr(self._ui_adapter, "_clarification_pending", False)
                    )
                    if (
                        not attach_only
                        and not from_queue
                        and not sending_answer
                        and self._daemon_session is not None
                        and await self._daemon_loop_is_live()
                    ):
                        attach_only = True
                        logger.info("Daemon loop already live; attaching without send_turn")
                    await execute_task_textual(
                        user_input=message,
                        daemon_session=self._daemon_session,
                        assistant_id=self._assistant_id,
                        session_state=self._session_state,
                        adapter=self._ui_adapter,
                        image_tracker=self._image_tracker,
                        sandbox_type=self._sandbox_type,
                        workspace=self._cwd,
                        context=CLIContext(
                            model=self._model_override,
                            model_params=self._model_params_override or {},
                            router_profile=self._router_profile_override,
                        ),
                        turn_stats=turn_stats,
                        skip_daemon_send_turn=attach_only,
                        clarification_mode=wire_clar,
                        sticky_preferred_subagent=sticky_subagent,
                        interaction_mode=(
                            interaction_mode_override if attach_only else wire_interaction
                        ),
                        autopilot_rail_id=autopilot_rail_id,
                        is_shutting_down=lambda: getattr(self, "_exit", False),
                    )
                    break
                except Exception as e:
                    # Resending needs content: the daemon rejects an empty
                    # ``loop_input``, so a contentless turn (prompt queued
                    # server-side and already cancelled) cannot be retried.
                    if (
                        attempt == 1
                        and self._daemon_session is not None
                        and is_daemon_connection_error(e)
                        and message.strip()
                    ):
                        try:
                            await self._daemon_session.ensure_connected()
                            with suppress(Exception):
                                await self._refresh_daemon_epoch()
                            logger.info("Retrying turn after daemon reconnect")
                            skip_daemon_send_turn = False
                            continue
                        except (ConnectionError, OSError, TimeoutError):
                            pass
                        except Exception:
                            logger.debug(
                                "Unexpected error during daemon reconnect retry",
                                exc_info=True,
                            )
                    raise
        except Exception as e:  # Resilient tool rendering
            # Attach-only idle timeout is benign: the prior turn had already
            # completed and no follow-on turn materialized. Surface it as an
            # informational message (not a red error) and fall through to
            # normal cleanup so the TUI returns to a ready state.
            if is_attach_idle_timeout(e):
                logger.info("Attach-only idle timeout: no follow-on turn; returning to ready")
                try:
                    await self._mount_message(AppMessage(_friendly_agent_execution_error(e)))
                except Exception:
                    logger.debug(
                        "Could not mount attach-timeout message (app closing?)", exc_info=True
                    )
            else:
                logger.exception("Agent execution failed")
                if is_daemon_connection_error(e):
                    display_err = friendly_daemon_connection_error(e)
                    error_title = "Daemon connection error"
                else:
                    display_err = _friendly_agent_execution_error(e)
                    error_title = "Agent error"
                # Ensure any in-flight tool calls don't remain stuck in "Running..."
                # when streaming aborts before tool results arrive.
                if self._ui_adapter:
                    self._ui_adapter.finalize_pending_tools_with_error(
                        f"{error_title}: {display_err}"
                    )
                    self._ui_adapter.finalize_pending_steps_with_error(
                        f"{error_title}: {display_err}"
                    )
                await self._try_recover_goal_completion_from_ledger()
                try:
                    await self._mount_message(ErrorMessage(f"{error_title}. {display_err}"))
                except Exception:
                    logger.debug("Could not mount error message (app closing?)", exc_info=True)
                # IG-807: keep a real user turn that died with the daemon
                # connection parked in the local queue instead of dropping it.
                # Attach-only turns are skipped — their prompt is already
                # queued server-side and re-sending would duplicate it.
                if is_daemon_connection_error(e) and not skip_daemon_send_turn:
                    if self._requeue_message_after_connection_failure(message):
                        self.notify(
                            "Daemon unreachable — message re-queued; "
                            "it will be sent once the daemon responds.",
                            timeout=4,
                        )
        finally:
            # Merge turn stats before cleanup — _cleanup_agent_task may raise
            # during teardown (widget removal on a torn-down DOM), and stats
            # should ideally be captured regardless.
            # exit() clears _inflight_turn_stats when it merges, so
            # checking for None prevents double-counting.
            if self._inflight_turn_stats is not None:
                self._session_stats.merge(turn_stats)
                self._inflight_turn_stats = None
            stale = turn_generation is not None and turn_generation != getattr(
                self, "_turn_generation", turn_generation
            )
            if stale:
                logger.debug("Skipping cleanup for superseded turn %s", turn_generation)
            elif getattr(self, "_exit", False):
                self._agent_running = False
                self._agent_worker = None
            else:
                await self._cleanup_agent_task()

    def _queue_drain_blocked(self) -> bool:
        """Return True while the paused loop still owes a human answer.

        A clarification or tool-approval card ends the turn stream without
        finishing the goal. Draining the queue in that window would send the
        queued goal as a `clarification_answer` instead of a new goal.
        """
        if self._has_active_qa_widget():
            return True
        adapter = getattr(self, "_ui_adapter", None)
        return bool(adapter is not None and getattr(adapter, "_clarification_pending", False))

    async def _process_next_from_queue(self) -> None:
        """Process the next message from the queue if any exist.

        Dequeues and processes the next pending message in FIFO order.
        Uses the `_processing_pending` flag to prevent reentrant execution.
        """
        if (
            self._processing_pending
            or not self._pending_messages
            or self._exit
            or self._queue_drain_blocked()
        ):
            return

        self._processing_pending = True
        try:
            msg = self._pending_messages.popleft()
            self._refresh_queued_goal_tips()

            await self._process_message(msg.text, msg.mode, from_queue=True)
        except Exception:
            logger.exception("Failed to process queued message")
            await self._mount_message(
                ErrorMessage(f"Failed to process queued message: {msg.text[:60]}")
            )
        finally:
            self._processing_pending = False

        # Command mode messages complete synchronously without spawning
        # a worker, so cleanup won't fire again. Continue draining the
        # queue if no worker was started.
        busy = self._agent_running or self._shell_running
        if not busy and self._pending_messages:
            await self._process_next_from_queue()

    async def _try_recover_goal_completion_from_ledger(self) -> None:
        """Mount persisted goal_completion when the stream aborted before the report card."""
        adapter = self._ui_adapter
        session = self._daemon_session
        if adapter is None or session is None or self._session_state is None:
            return
        if getattr(adapter, "_goal_completion_mounted_this_turn", False):
            return
        loop_id = self._session_state.loop_id
        if not loop_id:
            return
        try:
            from soothe_cli.tui.widgets.messages import REPORT_VARIANT
            from soothe_cli.tui.widgets.messages.assistant import AssistantMessage

            text = await session.fetch_goal_completion_text(loop_id)
            if not text:
                return
            msg = AssistantMessage(text, id=f"asst-recovered-{loop_id[:8]}", variant=REPORT_VARIANT)
            await self._mount_message(msg)
            await msg.write_initial_content()
            adapter._goal_completion_mounted_this_turn = True
            # The ledger proves the goal reached its terminal boundary even
            # though the stream died before STRANGE_LOOP_COMPLETED arrived —
            # release orphaned clarification state or the queue drain gate
            # stays latched (loop 4e55 incident).
            from soothe_cli.tui.textual_adapter import _release_stale_clarification_state

            if await _release_stale_clarification_state(adapter):
                self._refresh_queued_goal_tips()
            logger.info(
                "Recovered goal_completion from ledger for loop %s (%d chars)",
                loop_id[:8],
                len(text),
            )
        except Exception:
            logger.debug("goal_completion ledger recovery failed", exc_info=True)

    async def _cleanup_agent_task(self) -> None:
        """Clean up after agent task completes or is cancelled."""
        self._agent_running = False
        self._agent_worker = None

        # IG-796: the resume turn for a queued answer has completed —
        # promote the next waiting approval card to interactive head. This
        # keeps at most one answer in flight (matching the relay inbox's
        # FIFO answer pairing). No-op when the dock has no waiting cards.
        adapter = self._ui_adapter
        dock = getattr(adapter, "_approval_dock", None) if adapter is not None else None
        if dock is not None:
            with suppress(Exception):
                await dock.promote_next()

        # Restore input focus first so the user can type immediately
        # while remaining cleanup (spinner, tokens, deferred) runs.
        if self._primary_text_input() is not None:
            self.focus_primary_input()
        elif self._chat_input:
            self._chat_input.set_cursor_active(active=True)

        # When a plan-approve follow-on exec goal is pending (set by
        # ``STRANGE_LOOP_COMPLETED`` carrying ``follow_on``), the daemon
        # is about to enqueue / has already enqueued the exec goal. The
        # ``_daemon_loop_is_live`` probe + worker startup below takes a
        # network round-trip during which the thinking row would otherwise
        # go blank. Keep the "Submitting" spinner alive so the user sees
        # continuous activity through the plan→exec transition; the
        # re-attached turn's stream will replace it with a real phase label.
        adapter = self._ui_adapter
        plan_approve_follow_on = bool(
            adapter is not None and getattr(adapter, "_plan_approve_follow_on_pending", False)
        )
        if plan_approve_follow_on:
            from soothe_cli.display.spinner_labels import SPINNER_LABEL_SUBMITTING

            await self._set_spinner(SPINNER_LABEL_SUBMITTING)
        else:
            # Remove spinner if present
            await self._set_spinner(None)

        # Ensure token display is restored (in case of early cancellation).
        # Pass the cached approximate flag so an interrupted "+" isn't clobbered.
        self._refresh_token_displays(approximate=self._tokens_approximate)

        try:
            await self._maybe_drain_deferred()
        except Exception:
            logger.exception("Failed to drain deferred actions during agent cleanup")
            with suppress(Exception):
                await self._mount_message(
                    ErrorMessage(
                        "A deferred action failed after task completion. You may need to retry the operation."
                    )
                )

        # A paused loop is not a completed goal: keep the queue and its bar
        # intact until the human-answer turn actually finishes.
        if self._queue_drain_blocked():
            return

        # Only a daemon-owned successor turn may be observed attach-only. A
        # local queue head is unknown to the daemon and must be sent as a real
        # turn instead of being consumed by this reader.
        has_local_goal = bool(self._pending_messages)
        if (
            not self._exit
            and self._daemon_session is not None
            and adapter is not None
            and (plan_approve_follow_on or not has_local_goal)
            and self._runtime_backend_ready()
            and await self._daemon_loop_is_live()
        ):
            await self._attach_to_live_daemon_turn()
            return

        # No live follow-on turn to attach to — if a plan-approve follow-on
        # was pending, it never materialized (daemon crashed / exec goal
        # rejected). Clear the flag so the spinner is not stuck on
        # "Submitting" and drop the spinner to idle.
        adapter_after = self._ui_adapter
        if adapter_after is not None and getattr(
            adapter_after, "_plan_approve_follow_on_pending", False
        ):
            adapter_after._plan_approve_follow_on_pending = False
            await self._set_spinner(None)

        # Process next message from queue if any
        await self._process_next_from_queue()

    async def _attach_to_live_daemon_turn(self) -> None:
        """Attach the TUI reader to a daemon-owned successor turn.

        The daemon already queued that goal, so this never sends another
        `loop_input`. Locally queued goals stay in `_pending_messages` and are
        drained after this successor turn completes.
        """
        logger.info("Attaching TUI to daemon successor turn (skip send_turn)")
        await self._send_to_agent("", skip_daemon_send_turn=True)

    async def attach_confirmed_follow_on_turn(self, *, as_mode: str | None = None) -> None:
        """Attach the TUI reader to the daemon-owned follow-on continuation turn.

        The follow-on confirm is a control-plane signal: the daemon enqueues and
        runs the continuation goal (agent mode, or a plan-mode goal for "Draft a
        plan") without a client `loop_input`. Nothing would consume its frames
        until the operator typed again, so the confirmed handoff starts an
        attach-only reader — the same shape as the plan-approve successor
        attach, except the decision happens after the previous turn already
        tore down (no cleanup hook is left to attach from).

        `as_mode` is the confirmed continuation mode; it labels the attached
        reader (RFC-LOOP-031 D10) because the sticky composer mode is not the
        mode of the daemon-owned turn.
        """
        if self._exit or self._daemon_session is None:
            return
        if (
            not self._runtime_backend_ready()
            or self._ui_adapter is None
            or self._session_state is None
        ):
            return
        if self._agent_running:
            # An in-flight reader owns the stream socket; its teardown attaches
            # to the daemon successor turn.
            logger.info("Follow-on confirmed while a turn is running; skipping attach")
            return
        from soothe_cli.display.spinner_labels import SPINNER_LABEL_SUBMITTING

        await self._set_spinner(SPINNER_LABEL_SUBMITTING)
        logger.info("Attaching TUI to confirmed follow-on turn (skip send_turn)")
        await self._send_to_agent(
            "",
            skip_daemon_send_turn=True,
            interaction_mode_override="plan" if as_mode == "plan" else None,
        )
