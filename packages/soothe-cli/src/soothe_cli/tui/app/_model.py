"""Model switching, loop switching, and modal screen managers mixin."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from soothe_cli.tui.widgets.context_data import TokenUsageSnapshot

from textual.app import ScreenStackError
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.theme import Theme

from soothe_cli.display import theme
from soothe_cli.tui.app._theme_prefs import save_theme_preference
from soothe_cli.tui.app._types import (
    DeferredAction,
)
from soothe_cli.tui.widgets.messages import AppMessage, ErrorMessage
from soothe_cli.tui.widgets.welcome import WelcomeBanner

logger = logging.getLogger(__name__)


class _ModelMixin:
    """Model switching, loop switching, and modal screen managers."""

    async def _show_model_selector(
        self,
        *,
        extra_kwargs: dict[str, Any] | None = None,
    ) -> None:
        """Show interactive model selector as a modal screen.

        Args:
        extra_kwargs: Extra constructor kwargs from `--model-params`.
        """
        from functools import partial

        from soothe_cli.model_config import ModelSpec
        from soothe_cli.settings import settings
        from soothe_cli.tui.widgets.model_selector import ModelSelectorScreen

        def handle_result(result: tuple[str, str] | None) -> None:
            """Handle the model selector result."""
            if result is not None:
                model_spec, _ = result
                if self._agent_running or self._shell_running or self._connecting:
                    self._defer_action(
                        DeferredAction(
                            kind="model_switch",
                            execute=partial(
                                self._switch_model,
                                model_spec,
                                extra_kwargs=extra_kwargs,
                            ),
                        )
                    )
                    self.notify("Model will switch after current task completes.", timeout=3)
                else:
                    self.call_later(
                        partial(
                            self._switch_model,
                            model_spec,
                            extra_kwargs=extra_kwargs,
                        )
                    )
            # Refocus input after modal closes
            if self._chat_input:
                self._chat_input.focus_input()

        cur_model = settings.model_name
        cur_provider = settings.model_provider
        if self._model_override:
            parsed_cur = ModelSpec.try_parse(self._model_override.strip())
            if parsed_cur:
                cur_provider, cur_model = parsed_cur.provider, parsed_cur.model
            else:
                cur_model = self._model_override.strip()
                cur_provider = cur_provider or ""

        preloaded: tuple[list[tuple[str, str]], str | None, dict[str, dict[str, Any]]] | None = None
        wire_creds: dict[str, bool | None] | None = None
        if self._daemon_session is not None:
            if self._preloaded_model_data is not None:
                preloaded = self._preloaded_model_data
                wire_creds = self._wire_credential_map
            else:
                from soothe_cli.model_config import parse_models_list_response

                try:
                    resp = await self._daemon_session.list_models()
                except Exception as exc:
                    logger.exception("daemon list_models failed")
                    await self._mount_message(
                        ErrorMessage(f"Could not load models from daemon: {exc}")
                    )
                    return
                all_models, default_spec, profiles, wire_creds = parse_models_list_response(resp)
                preloaded = (all_models, default_spec, profiles)
                if not all_models:
                    await self._mount_message(
                        ErrorMessage(
                            "Daemon returned no models. Check providers and `models:` lists in the daemon host nano.yml."
                        ),
                    )
                    return

        screen = ModelSelectorScreen(
            current_model=cur_model,
            current_provider=cur_provider,
            cli_profile_override=self._profile_override,
            preloaded=preloaded,
            wire_credential_map=wire_creds,
        )
        self.push_screen(screen, handle_result)

    def _register_custom_themes(self) -> None:
        """Register all custom themes (built-in LC + user-defined) with Textual."""
        for name, entry in theme.ThemeEntry.REGISTRY.items():
            if entry.custom:
                c = entry.colors
                try:
                    self.register_theme(
                        Theme(
                            name=name,
                            primary=c.primary,
                            secondary=c.secondary,
                            accent=c.accent,
                            foreground=c.foreground,
                            background=c.background,
                            surface=c.surface,
                            panel=c.panel,
                            warning=c.warning,
                            error=c.error,
                            success=c.success,
                            dark=entry.dark,
                            variables={
                                "footer-key-foreground": c.primary,
                            },
                        )
                    )
                except Exception:
                    logger.warning(
                        "Failed to register theme '%s'; skipping",
                        name,
                        exc_info=True,
                    )

    async def _show_theme_selector(self) -> None:
        """Show interactive theme selector as a modal screen."""
        from soothe_cli.tui.widgets.theme_selector import ThemeSelectorScreen

        # Capture scroll state.  The submit handler may have already caused
        # a reflow that re-anchored to the bottom, so we save the *current*
        # offset and release the anchor to prevent further drift while the
        # modal is open.
        chat = self.query_one("#chat", VerticalScroll)
        saved_y = chat.scroll_y
        was_anchored = chat.is_anchored
        chat.release_anchor()

        def handle_result(result: str | None) -> None:
            """Handle the theme selector result."""
            if result is not None:
                self.theme = result
                self.refresh_css(animate=False)

                async def _persist() -> None:
                    try:
                        ok = await asyncio.to_thread(save_theme_preference, result)
                        if not ok:
                            self.notify(
                                "Theme applied for this session but could not be saved. Check logs for details.",
                                severity="warning",
                                timeout=6,
                                markup=False,
                            )
                    except Exception:
                        logger.warning(
                            "Failed to persist theme preference",
                            exc_info=True,
                        )
                        self.notify(
                            "Theme applied for this session but could not be saved. Check logs for details.",
                            severity="warning",
                            timeout=6,
                            markup=False,
                        )

                self.call_later(_persist)
            # Restore scroll position, then re-anchor if it was anchored.
            chat.scroll_to(y=saved_y, animate=False)
            if was_anchored:
                chat.anchor()
            if self._chat_input:
                self._chat_input.focus_input()

        screen = ThemeSelectorScreen(current_theme=self.theme)
        self.push_screen(screen, handle_result)

    async def _show_notification_settings(self) -> None:
        """Show notification settings modal."""
        from soothe_cli.model_config import is_warning_suppressed
        from soothe_cli.tui.widgets.notification_settings import (
            WARNING_TOGGLES,
            NotificationSettingsScreen,
        )

        suppressed: set[str] = set()
        try:
            for key, _ in WARNING_TOGGLES:
                if await asyncio.to_thread(is_warning_suppressed, key):
                    suppressed.add(key)
        except Exception:
            logger.warning("Failed to read notification settings", exc_info=True)
            suppressed = set()
            self.notify(
                "Could not read notification preferences. Showing defaults.",
                severity="warning",
                timeout=6,
                markup=False,
            )

        def handle_result(_result: None) -> None:
            if self._chat_input:
                self._chat_input.focus_input()

        screen = NotificationSettingsScreen(suppressed=suppressed)
        self.push_screen(screen, handle_result)

    async def _show_mcp_viewer(self) -> None:
        """Show read-only MCP server/tool viewer as a modal screen."""
        from soothe_cli.tui.widgets.mcp_viewer import MCPViewerScreen

        server_info = self._mcp_server_info
        if server_info is None:
            server_info = await self._fetch_mcp_status()
        screen = MCPViewerScreen(server_info=server_info or [])

        def handle_result(result: None) -> None:  # noqa: ARG001
            if self._chat_input:
                self._chat_input.focus_input()

        self.push_screen(screen, handle_result)

    async def _fetch_mcp_status(self) -> list[dict[str, Any]] | None:
        """Fetch MCP server status from daemon for the viewer."""
        if self._daemon_session is None:
            return None
        try:
            resp = await self._daemon_session.get_mcp_status()
        except Exception:  # noqa: BLE001
            return None
        return resp.get("servers")

    async def _load_token_usage_snapshot(self) -> TokenUsageSnapshot:
        """Build the token usage snapshot for the context modal."""
        from soothe_cli.settings import settings
        from soothe_cli.tui.widgets.context_data import load_token_usage_snapshot

        inflight = self._inflight_turn_stats
        return await load_token_usage_snapshot(
            context_tokens=self._loop_token_total(),
            approximate=self._tokens_approximate,
            loop_id=self._lc_loop_id,
            daemon_session=self._daemon_session,
            model_name=settings.model_name,
            context_limit=settings.model_context_limit,
            input_tokens=inflight.input_tokens if inflight else 0,
            output_tokens=inflight.output_tokens if inflight else 0,
            cache_read_tokens=inflight.cache_read_tokens if inflight else 0,
            cache_creation_tokens=inflight.cache_creation_tokens if inflight else 0,
        )

    async def _show_context_viewer(self) -> None:
        """Show token usage and context engine goal DAG as a modal screen."""
        from soothe_cli.tui.widgets.context_viewer import ContextViewerScreen

        def handle_result(result: None) -> None:  # noqa: ARG001
            if self._chat_input:
                self._chat_input.focus_input()

        loop_id = self._lc_loop_id
        initial_snapshot = await self._load_token_usage_snapshot()
        screen = ContextViewerScreen(
            loop_id=loop_id,
            daemon_session=self._daemon_session,
            load_token_snapshot=self._load_token_usage_snapshot,
            initial_token_snapshot=initial_snapshot,
        )
        self.push_screen(screen, handle_result)

    async def _show_tasks_screen(self) -> None:
        """Show the background-task panel (cron jobs + loops) as a modal screen."""
        from soothe_cli.tui.widgets.tasks_panel import TasksScreen

        def handle_result(result: None) -> None:  # noqa: ARG001
            if self._chat_input:
                self._chat_input.focus_input()

        self.push_screen(TasksScreen(daemon_session=self._daemon_session), handle_result)

    async def _show_help_screen(self) -> None:
        """Show slash commands and keyboard shortcuts as a modal screen."""
        from soothe_cli.tui.widgets.help_screen import HelpScreen

        def handle_result(result: None) -> None:  # noqa: ARG001
            if self._chat_input:
                self._chat_input.focus_input()

        self.push_screen(HelpScreen(), handle_result)

    async def _submit_autopilot_job(self, task: str) -> None:
        """Submit an autopilot goal via the normal loop submission path.

        Parses an optional leading rail id from ``[rail_name] <goal>``. When the
        first token matches a builtin rail id, it is used as ``autopilot_rail_id``
        and forwarded through the loop_input wire so ``StrangeLoop.run_with_progress``
        binds a ``LoopRailInterpreter`` for this goal. When no rail prefix is
        present, the goal runs as a normal loop turn (no rail).

        This bypasses ``AutopilotService.submit_task()`` — the goal is submitted
        like any other user message via the daemon's loop_input dispatcher.

        Args:
        task: Task description, optionally prefixed with ``[rail_name]``.
        """
        from soothe.rails.catalog import BUILTIN_RAIL_IDS

        from soothe_cli.runtime import load_config
        from soothe_cli.tui.widgets.messages import (
            AppMessage,
            ErrorMessage,
            UserMessage,
        )

        # Parse optional rail prefix: ``/autopilot [rail_name] <goal>``.
        tokens = task.split(None, 1)
        rail_id: str | None = None
        goal_text = task
        if len(tokens) >= 2 and tokens[0] in BUILTIN_RAIL_IDS:
            rail_id = tokens[0]
            goal_text = tokens[1].strip()
        else:
            # No rail prefix — send "auto" so the StrangeLoop auto-picks a
            # rail via ``resolve_rail_for_job`` instead of running without one.
            rail_id = "auto"

        if not goal_text:
            await self._mount_message(UserMessage(f"/autopilot {task}"))
            await self._mount_message(
                AppMessage(
                    "Usage: /autopilot [rail_name] <task description>\n"
                    "Example: /autopilot hotfix fix the login bug"
                )
            )
            return

        display = (
            f"/autopilot {task}" if rail_id and rail_id != "auto" else f"/autopilot {goal_text}"
        )
        await self._mount_message(UserMessage(display))

        # Verify the daemon is live before submitting via the loop path.
        from soothe_client import is_daemon_live, websocket_url_from_config

        cfg = load_config()
        ws_url = websocket_url_from_config(cfg)
        if not await is_daemon_live(ws_url, timeout=5.0):
            await self._mount_message(
                ErrorMessage("Daemon not running. Start with 'soothed start'.")
            )
            return

        # Submit via the normal loop submission path (not autopilot_submit RPC).
        # _send_to_agent → execute_task_textual → daemon_session.send_turn →
        # loop_input RPC → run_with_progress(autopilot_rail_id=rail_id).
        try:
            await self._send_to_agent(goal_text, autopilot_rail_id=rail_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Autopilot loop submission failed")
            await self._mount_message(ErrorMessage(f"Failed to submit autopilot goal: {exc}"))
            return

        if rail_id and rail_id != "auto":
            self.notify(f"Autopilot goal submitted (rail: {rail_id})", timeout=5)
            logger.info(
                "Submitted autopilot goal via loop path (rail=%s): %s",
                rail_id,
                goal_text[:50],
            )
        else:
            self.notify("Autopilot goal submitted", timeout=5)
            logger.info("Submitted autopilot goal via loop path: %s", goal_text[:50])

    async def _submit_cron_job(self, text: str, *, slash_input: str | None = None) -> None:
        """Submit a cron job via WebSocket (like CLI `soothe cron add`).

        Args:
        text: Natural language schedule and task description.
        slash_input: Original slash command for chat display.
        """
        from soothe_client import (
            async_command_client_from_config,
            is_daemon_live,
            websocket_url_from_config,
        )

        from soothe_cli.runtime import load_config
        from soothe_cli.tui.widgets.messages import AppMessage, ErrorMessage, UserMessage

        display = slash_input or f"/cron {text}"
        await self._mount_message(UserMessage(display))

        cfg = load_config()
        ws_url = websocket_url_from_config(cfg)
        if not await is_daemon_live(ws_url, timeout=5.0):
            await self._mount_message(
                ErrorMessage("Daemon not running. Start with 'soothed start'.")
            )
            return

        try:
            client = async_command_client_from_config(cfg)
            result = await client.cron_add(text)
        except RuntimeError as exc:
            message = str(exc)
            if "Autopilot is disabled" in message:
                await self._mount_message(AppMessage(message))
            else:
                await self._mount_message(ErrorMessage(message))
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Cron submit failed")
            await self._mount_message(ErrorMessage(f"Failed to submit cron job: {exc}"))
            return

        job = result.get("job") or {}
        job_id = job.get("id", "")
        if not job_id:
            await self._mount_message(ErrorMessage("No job id returned from daemon"))
            return

        next_run = str(job.get("next_run", ""))[:19]
        self.notify(f"Cron job scheduled: {job_id[:8]}", timeout=5)
        await self._mount_message(
            AppMessage(
                f"Scheduled job {job_id[:12]}: {job.get('description', text)}\n"
                f"Next run: {next_run or 'unknown'}"
            )
        )
        logger.info("Submitted cron job %s: %s", job_id, text[:50])

    async def _show_loop_selector(self) -> None:
        """Show interactive loop selector as a modal screen."""
        from functools import partial

        from soothe_cli.loops.sessions import get_loop_limit
        from soothe_cli.tui.widgets.loop_selector import LoopSelectorScreen

        current = self._session_state.loop_id if self._session_state else None
        loop_limit = get_loop_limit()

        def handle_result(result: str | None) -> None:
            """Handle the loop selector result."""
            if result is not None:
                if self._agent_running or self._shell_running or self._connecting:
                    self._defer_action(
                        DeferredAction(
                            kind="loop_switch",
                            execute=partial(self._resume_loop_via_daemon, result),
                        )
                    )
                    self.notify("Loop will switch after current task completes.", timeout=3)
                else:
                    self.call_later(self._resume_loop_via_daemon, result)
            if self._chat_input:
                self._chat_input.focus_input()

        screen = LoopSelectorScreen(
            current_loop=current,
            loop_limit=loop_limit,
            daemon_session=self._daemon_session,
            workspace=getattr(self, "_cwd", None),
        )
        self.push_screen(screen, handle_result)

    async def _resume_loop_via_daemon(self, loop_id: str) -> None:
        """Resume a loop by subscribing to daemon events.

        Similar to continuing a loop in the CLI, but uses `loop_subscribe` RPC to attach
        to the loop's event stream.

        Args:
        loop_id: The loop ID to resume/attach.
        """
        if not self._daemon_session:
            await self._mount_message(AppMessage("Cannot switch loops: no daemon connection"))
            return

        if not self._session_state:
            await self._mount_message(AppMessage("Cannot switch loops: no active session"))
            return

        # Skip if already on this loop
        if self._session_state.loop_id == loop_id:
            await self._mount_message(AppMessage(f"Already on loop: {loop_id}"))
            return

        if self._loop_switching:
            await self._mount_message(AppMessage("Loop switch already in progress."))
            return

        # Save previous state for rollback on failure
        prev_loop_id = self._lc_loop_id
        prev_session_loop = self._session_state.loop_id
        self._loop_switching = True
        if self._chat_input:
            self._chat_input.set_cursor_active(active=False)

        try:
            self._update_status(f"Attaching to loop: {loop_id}")

            # Stop any passive stream reader before re-bootstrap on the same
            # websocket. Otherwise it can consume connection-ack/control frames
            # intended for ``switch_loop`` and cause intermittent attach timeouts.
            await self._stop_bg_event_worker(wait_timeout=2.0)

            # Clear conversation (similar to /clear, without creating a new loop)
            self._pending_messages.clear()
            self._refresh_queued_goal_tips()
            await self._clear_messages()
            self._reset_loop_token_usage(None)
            self._update_status("")

            status = await self._daemon_session.switch_loop(loop_id)
            if status.get("type") == "error":
                raise RuntimeError(str(status.get("message", "loop switch failed")))
            self._session_state.loop_id = loop_id
            self._lc_loop_id = loop_id
            self._clear_loop_session_overrides()

            self._update_welcome_banner(
                loop_id,
                missing_message="Welcome banner not found during loop switch to %s",
                warn_if_missing=False,
            )

            # Render historical transcript before live events start arriving on the
            # new subscription (RFC-413). Awaiting (rather than scheduling) guarantees
            # painting order: prior history first, then live frames.
            await self._load_loop_history(loop_id=loop_id)

            # Start consuming daemon events for this loop
            self._bg_event_worker = self.run_worker(
                self._consume_daemon_events_background(),
                exclusive=False,
                group="daemon-event-reader",
            )

        except Exception as exc:
            logger.exception("Failed to attach to loop %s", loop_id)
            # Restore previous loop ID so the user can retry
            self._session_state.loop_id = prev_session_loop
            self._lc_loop_id = prev_loop_id
            self._update_welcome_banner(
                prev_session_loop,
                missing_message=(
                    "Welcome banner not found during rollback to loop %s; banner may display stale id"
                ),
                warn_if_missing=True,
            )
            await self._mount_message(
                AppMessage(f"Failed to attach to loop {loop_id}: {exc}. Use /resume to try again.")
            )
        finally:
            self._loop_switching = False
            if self._chat_input:
                self._chat_input.set_cursor_active(active=True)
                self._chat_input.focus_input()

    def _update_welcome_banner(
        self,
        loop_id: str,
        *,
        missing_message: str,
        warn_if_missing: bool,
    ) -> None:
        """Update the welcome banner when the banner is mounted.

        Args:
        loop_id: Active loop id to display on the banner.
        missing_message: Log message template when banner is missing.
        warn_if_missing: Whether to log missing-banner cases at warning level.
        """
        try:
            banner = self.query_one("#welcome-banner", WelcomeBanner)
            banner.update_loop_id(loop_id)
        except NoMatches:
            if warn_if_missing:
                logger.warning(missing_message, loop_id)
            else:
                logger.debug(missing_message, loop_id)

    def _clear_loop_model_override(self) -> None:
        """Drop per-loop model override; next turns use config/CLI defaults."""
        from soothe_cli.settings import settings

        self._model_override = None
        self._model_params_override = None
        if self._status_bar:
            self._status_bar.set_model(
                provider=settings.model_provider or "",
                model=settings.model_name or "",
            )

    def _clear_loop_router_profile_override(self) -> None:
        """Drop per-loop router profile override; next turns use config active."""
        self._router_profile_override = None

    def _clear_loop_session_overrides(self) -> None:
        """Clear per-loop `/model` and `/model-router` session overrides."""
        self._clear_loop_model_override()
        self._clear_loop_router_profile_override()

    async def _switch_router_profile(self, profile_name: str) -> None:
        """Set the loop-scoped router profile override.

        Args:
        profile_name: Name from daemon `router_profiles`.
        """
        name = profile_name.strip()
        if not name:
            await self._mount_message(ErrorMessage("Model router name is empty."))
            return
        if self._router_profile_override == name:
            await self._mount_message(
                AppMessage(f"Already using model router {name} for this loop")
            )
            return
        self._router_profile_override = name
        await self._mount_message(
            AppMessage(
                f"Switched this loop to model router {name} "
                "(session only; config active profile unchanged)."
            )
        )

    async def _show_router_profile_selector(self) -> None:
        """Open the router profile selector modal."""
        from soothe_cli.tui.widgets.router_profile_selector import RouterProfileSelectorScreen

        profiles, active_default = await self._load_router_profile_catalog()
        if not profiles:
            await self._mount_message(
                ErrorMessage("No model router profiles available from the daemon.")
            )
            return

        screen = RouterProfileSelectorScreen(
            profiles,
            active_default=active_default,
            current_override=self._router_profile_override,
        )

        def handle_result(result: str | None) -> None:
            if result is None:
                return

            async def _apply() -> None:
                if result == "--clear":
                    self._clear_loop_router_profile_override()
                    await self._mount_message(
                        AppMessage("Cleared loop model router; using config active profile.")
                    )
                    return
                await self._switch_router_profile(result)

            self.run_worker(_apply(), exclusive=False)

        self.push_screen(screen, handle_result)

    async def _load_router_profile_catalog(self) -> tuple[list[str], str | None]:
        """Fetch router profile names and active default from the daemon."""
        if self._daemon_session is None:
            return [], None
        try:
            resp = await self._daemon_session.list_models()
        except Exception:
            logger.exception("Failed to load router profiles from daemon")
            return [], None
        rows = resp.get("router_profiles") if isinstance(resp, dict) else None
        names: list[str] = []
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    n = str(row.get("name", "")).strip()
                else:
                    n = str(row).strip()
                if n and n not in names:
                    names.append(n)
        active = resp.get("active_router_profile") if isinstance(resp, dict) else None
        active_s = active.strip() if isinstance(active, str) and active.strip() else None
        return names, active_s

    async def _switch_model(
        self,
        model_spec: str,
        *,
        extra_kwargs: dict[str, Any] | None = None,
    ) -> None:
        """Switch model for the current loop without changing `nano.yml`.

        The override is sent on each websocket `input` (resolved on the daemon
        host). Global `settings` and on-disk defaults are not updated; use
        `/model --default` to persist a new default.

        Args:
        model_spec: The model specification to switch to.

        Can be in `provider:model` format
        (e.g., `'anthropic:claude-sonnet-4-5'`) or just the model name
        for auto-detection.
        extra_kwargs: Extra constructor kwargs from `--model-params`.
        """
        from soothe_cli.model_config import ModelSpec
        from soothe_cli.settings import detect_provider, settings

        logger.info("Switching model to %s", model_spec)

        if self._model_switching:
            await self._mount_message(AppMessage("Model switch already in progress."))
            return

        self._model_switching = True
        try:
            # Defensively strip leading colon in case of empty provider,
            # treat ":claude-opus-4-6" as "claude-opus-4-6"
            model_spec = model_spec.removeprefix(":")

            if not self._runtime_backend_ready():
                await self._mount_message(
                    ErrorMessage("No execution backend is configured for this session.")
                )
                return

            parsed = ModelSpec.try_parse(model_spec)
            if parsed:
                provider: str | None = parsed.provider
                model_name = parsed.model
            else:
                model_name = model_spec
                provider = detect_provider(model_spec)

            # Build the provider:model spec for the configurable middleware.
            display = model_spec
            if provider and not parsed:
                display = f"{provider}:{model_name}"

            # Effective model for this loop (session override wins over CLI defaults).
            prior_effective = (
                self._model_override or f"{settings.model_provider}:{settings.model_name}"
            ).strip()
            if display.strip() == prior_effective:
                await self._mount_message(AppMessage(f"Already using {display} for this loop"))
                return

            if self._daemon_session is None:
                await self._mount_message(
                    ErrorMessage("Not connected to the daemon; cannot switch models.")
                )
                return

            self._model_override = display
            self._model_params_override = extra_kwargs
            bar_provider = (parsed.provider if parsed else (provider or "")) or ""
            bar_model = (parsed.model if parsed else model_name) or ""
            if self._status_bar:
                self._status_bar.set_model(provider=bar_provider, model=bar_model)
            await self._mount_message(
                AppMessage(
                    f"Switched this loop to {display} for daemon turns "
                    f"(session only; daemon host default in nano.yml unchanged).",
                ),
            )
            logger.info("Model override set to %s for daemon-backed TUI session", display)

            # Anchor to bottom so the confirmation message is visible
            with suppress(NoMatches, ScreenStackError):
                self.query_one("#chat", VerticalScroll).anchor()
        finally:
            self._model_switching = False

    async def _set_default_model(self, model_spec: str) -> None:
        """Set the default model in config without switching the current session.

        Updates `[models].default` in daemon `nano.yml` so that
        future CLI launches use this model. Does not affect the running session.

        Args:
        model_spec: The model specification (e.g., `'anthropic:claude-opus-4-6'`).
        """
        from soothe_cli.model_config import ModelSpec, save_default_model
        from soothe_cli.settings import detect_provider

        model_spec = model_spec.removeprefix(":")

        parsed = ModelSpec.try_parse(model_spec)
        if not parsed:
            provider = detect_provider(model_spec)
            if provider:
                model_spec = f"{provider}:{model_spec}"

        if await asyncio.to_thread(save_default_model, model_spec):
            await self._mount_message(AppMessage(f"Default model set to {model_spec}"))
        else:
            await self._mount_message(
                ErrorMessage("Could not save default model. Check permissions for ~/SOOTHE_HOME/")
            )

    async def _clear_default_model(self) -> None:
        """Remove the default model from config.

        After clearing, future launches fall back to `[models].recent` or
        environment auto-detection.
        """
        from soothe_cli.model_config import clear_default_model

        if await asyncio.to_thread(clear_default_model):
            await self._mount_message(
                AppMessage(
                    "Default model cleared. Future launches will use recent model or auto-detect."
                )
            )
        else:
            await self._mount_message(
                ErrorMessage("Could not clear default model. Check permissions for ~/SOOTHE_HOME/")
            )

    # SOOTHE: Slash command actions
