"""Conversation history loading, daemon event consumption, and thin binder delegation."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Any

from soothe_client.core.events import (
    STRANGE_LOOP_COMPLETED,
    STRANGE_LOOP_PLAN_PHASE,
    STRANGE_LOOP_STEP_COMPLETED,
)
from textual.content import Content

from soothe_cli.runtime.presentation.duration_format import format_duration_ms
from soothe_cli.runtime.state.session_stats import format_token_count
from soothe_cli.tui.app._types import _LoopHistoryPayload
from soothe_cli.tui.widgets.messages import AppMessage

logger = logging.getLogger(__name__)


class _HistoryMixin:
    """History conversion, loading, and daemon WebSocket event consumption."""

    async def _stop_bg_event_worker(self, *, wait_timeout: float = 2.0) -> None:
        """Cancel and await the passive daemon event worker, if running.

        This keeps loop re-bootstrap and active turns from racing with an old
        background reader on the same websocket.
        """
        worker = getattr(self, "_bg_event_worker", None)
        if worker is None:
            return
        worker.cancel()
        with suppress(Exception):
            await asyncio.wait_for(worker.wait(), timeout=wait_timeout)
        self._bg_event_worker = None

    # ------------------------------------------------------------------
    # I/O: resume reads from the daemon's bound card ledger (RFC-631).
    # The daemon owns derivation and exposes ``loop_history_fetch`` via
    # the goal-snapshot + live-tail contract. Pure conversion logic lives
    # in `soothe_cli.display.card_binder`.
    # ------------------------------------------------------------------

    async def _fetch_loop_history_data(self, loop_id: str) -> _LoopHistoryPayload:
        """Fetch conversation history from goal snapshots + live card tail.

        Args:
        loop_id: Loop id.

        Returns:
        Payload containing converted message data and the persisted
        context-token count.
        """
        if self._daemon_session is None:
            return _LoopHistoryPayload([], 0)

        from soothe_client.display.card_ledger import card_from_wire_dict, card_to_wire_dict
        from soothe_client.display.snapshot_types import GoalDisplaySnapshot

        from soothe_cli.display.card_binder import (
            merge_consecutive_assistant_cards,
            sanitize_resume_display_cards,
        )

        try:
            response = await self._daemon_session.fetch_loop_history(loop_id)
        except Exception:
            logger.warning("loop_history_fetch failed for %s", loop_id, exc_info=True)
            return _LoopHistoryPayload([], 0)

        if not getattr(response, "success", False):
            return _LoopHistoryPayload([], 0)

        context_tokens = int(getattr(response, "context_tokens", 0) or 0)
        pending_follow_on = getattr(response, "pending_follow_on", None)
        goals_raw = getattr(response, "goals", []) or []
        goal_dicts = tuple(g for g in goals_raw if isinstance(g, dict))

        wire_cards: list[dict[str, Any]] = []
        for goal_raw in goal_dicts:
            goal = GoalDisplaySnapshot.from_wire_dict(goal_raw)
            wire_cards.extend(card_to_wire_dict(card) for card in goal.display_cards)
        for card in getattr(response, "live_cards", []) or []:
            if isinstance(card, dict):
                wire_cards.append(card)

        if not wire_cards:
            return _LoopHistoryPayload(
                [], context_tokens, goal_dicts, pending_follow_on=pending_follow_on
            )

        try:
            data = [card_from_wire_dict(c) for c in wire_cards]
        except Exception:
            logger.warning(
                "Failed to deserialize loop history payload for %s",
                loop_id,
                exc_info=True,
            )
            return _LoopHistoryPayload(
                [], context_tokens, goal_dicts, pending_follow_on=pending_follow_on
            )

        data = sanitize_resume_display_cards(merge_consecutive_assistant_cards(data))

        return _LoopHistoryPayload(
            data, context_tokens, goal_dicts, pending_follow_on=pending_follow_on
        )

    async def _show_goal_history(self) -> None:
        """Render structured goal history snapshots."""
        loop_id = self._lc_loop_id or (self._session_state.loop_id if self._session_state else None)
        if not loop_id:
            await self._mount_message(AppMessage("No active loop."))
            return

        payload = await self._fetch_loop_history_data(loop_id)
        goals = payload.goals
        if not goals:
            await self._mount_message(AppMessage("No completed goals recorded yet."))
            return

        lines: list[str] = []
        for index, goal_raw in enumerate(goals, start=1):
            if not isinstance(goal_raw, dict):
                continue
            goal_text = str(goal_raw.get("goal_text") or "").strip() or f"Goal {index}"
            status = str(goal_raw.get("status") or "completed")
            card_count = int(goal_raw.get("card_count") or 0)
            completion = str(goal_raw.get("goal_completion") or "").strip()
            if len(completion) > 120:
                completion = completion[:117] + "..."
            lines.append(f"Goal {index} [{status}] — {goal_text}")
            lines.append(f"  cards: {card_count}")
            duration_ms = int(goal_raw.get("duration_ms") or 0)
            tokens_used = int(goal_raw.get("tokens_used") or 0)
            if duration_ms or tokens_used:
                lines.append(
                    f"  duration: {format_duration_ms(duration_ms)}"
                    f" · tokens: {format_token_count(tokens_used)}"
                )
            if completion:
                lines.append(f"  completion: {completion}")
            lines.append("")

        await self._mount_message(AppMessage("\n".join(lines).rstrip()))

    async def _upgrade_loop_message_link(
        self,
        widget: AppMessage,
        *,
        prefix: str,
        loop_id: str,
    ) -> None:
        """Upgrade a plain status message to a linked one when URL resolves.

        Args:
        widget: The already-mounted app message.
        prefix: Text prefix before the loop id.
        loop_id: Loop id.
        """
        try:
            loop_msg = await self._build_loop_status_line(prefix, loop_id)
            if not isinstance(loop_msg, Content):
                logger.debug(
                    "Skipping loop link upgrade for %s: URL did not resolve",
                    loop_id,
                )
                return
            if widget.parent is None:
                logger.debug(
                    "Skipping loop link upgrade for %s: widget no longer mounted",
                    loop_id,
                )
                return
            # Keep serialized content in sync with the rendered content.
            widget._content = loop_msg
            widget.update(loop_msg)
        except Exception:
            logger.warning(
                "Failed to upgrade loop message link for %s",
                loop_id,
                exc_info=True,
            )

    def _schedule_loop_message_link(
        self,
        widget: AppMessage,
        *,
        prefix: str,
        loop_id: str,
    ) -> None:
        """Schedule loop URL link resolution and apply updates in the background.

        Args:
        widget: The message widget to update.
        prefix: Text prefix before the loop id.
        loop_id: Loop id.
        """
        self.run_worker(
            self._upgrade_loop_message_link(
                widget,
                prefix=prefix,
                loop_id=loop_id,
            ),
            exclusive=False,
        )

    def _merge_stream_token_event(self, namespace: Any, mode: Any, data: Any) -> None:
        """Fold authoritative loop-token events into the display (viewer path).

        Active turns merge `total_tokens_used` from StrangeLoop lifecycle
        events inside the turn stream loop (`textual_adapter`); a TUI attached
        to an already-running loop only runs this passive consumer, so without
        this the accumulated status-bar total stays frozen at its attach-time
        seed while the loop burns tokens. Card frames are handled earlier by
        `_apply_card_wire_frame`; this is best-effort and never raises.
        """
        if namespace:
            return
        adapter = getattr(self, "_ui_adapter", None)
        if adapter is None or mode != "custom" or not isinstance(data, dict):
            return
        from soothe_cli.tui.textual_adapter import _apply_backend_loop_tokens_event

        event_type = str(data.get("type", ""))
        if event_type == STRANGE_LOOP_STEP_COMPLETED:
            _apply_backend_loop_tokens_event(
                adapter,
                data,
                source="step_completed",
                step_id=str(data.get("step_id", "")),
            )
        elif event_type == STRANGE_LOOP_COMPLETED:
            _apply_backend_loop_tokens_event(adapter, data, source="completed")
        elif event_type == STRANGE_LOOP_PLAN_PHASE:
            _apply_backend_loop_tokens_event(adapter, data, source="plan_phase")

    async def _consume_daemon_events_background(self) -> None:
        """Consume daemon websocket events for an already-running loop subscription.

        Applies `soothe.card.*` frames so a detached/attached TUI stays in sync with the
        display ledger without rebinding structural cards from raw stream chunks.
        """
        if not self._daemon_session:
            return

        logger.info("Starting background event consumer for subscribed loop")

        try:
            chunk_source = self._daemon_session.iter_turn_chunks()
            async for chunk in chunk_source:
                if not isinstance(chunk, (list, tuple)) or len(chunk) != 3:
                    logger.debug("Skipping invalid stream chunk: %s", type(chunk).__name__)
                    continue

                _namespace, mode, data = chunk
                if mode == "custom" and await self._apply_card_wire_frame(data):
                    continue
                self._merge_stream_token_event(_namespace, mode, data)

        except asyncio.CancelledError:
            logger.info("Background event consumer cancelled")
        except ConnectionError as exc:
            logger.warning("Background event consumer lost daemon connection: %s", exc)
            if self._daemon_session is not None:
                try:
                    await self._daemon_session.ensure_connected()
                    with suppress(Exception):
                        await self._refresh_daemon_epoch()
                    with suppress(Exception):
                        # IG-807 follow-up: apply buffered frames missed
                        # while the connection was down (card-bearing only).
                        await self._replay_missed_stream_frames()
                    logger.info("Daemon session reconnected after background consumer disconnect")
                except Exception:
                    logger.debug(
                        "Background consumer reconnect failed",
                        exc_info=True,
                    )
        except Exception as exc:
            logger.warning("Background event consumer error: %s", exc)
        finally:
            self._bg_event_worker = None
            # If an agent turn was active (e.g. the loop completed while the
            # background consumer was reading), perform the same cleanup that
            # _run_agent_task's finally block would: re-enable input, clear
            # spinner, drain deferred actions, and process queued messages.
            if self._agent_running:
                with suppress(Exception):
                    await self._cleanup_agent_task()
            logger.info("Background event consumer stopped")
