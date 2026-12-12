"""Run command for Soothe CLI."""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from rich.console import Console
from rich.markup import escape
from soothe_client.paths import SOOTHE_HOME
from soothe_client.utils.logging import resolve_cli_log_level

from soothe_cli.cli.execution import run_headless, run_tui
from soothe_cli.runtime import load_config, setup_logging

if TYPE_CHECKING:
    from soothe_cli.config import CLIConfig

logger = logging.getLogger(__name__)

_LABEL_WIDTH = 10
"""Left-column width for the exit summary (longest label + two spaces)."""

console = Console(stderr=True)


def _echo_summary_row(label: str, value: str) -> None:
    """Print one aligned dim-label/bold-value row of the exit summary."""
    console.print(f"[dim]{label:<{_LABEL_WIDTH}}[/dim][bold]{escape(value)}[/bold]")


async def _fetch_session_topic(cfg: CLIConfig, loop_id: str) -> str:
    """Look up the loop's resume-picker topic label via the daemon RPC."""
    from soothe_client import protocol1_rpc, websocket_url_from_config

    try:
        response = await protocol1_rpc(
            websocket_url_from_config(cfg),
            "loop_list",
            {"limit": 200, "filter": {"exclude_empty": False}},
            timeout=5.0,
        )
    except Exception:
        return ""
    if not isinstance(response, dict) or "error" in response:
        return ""
    loops = response.get("loops", [])
    if not isinstance(loops, list):
        return ""
    for loop in loops:
        if isinstance(loop, dict) and loop.get("loop_id") == loop_id:
            return str(loop.get("topic") or loop.get("prompt") or "").strip()
    return ""


def _echo_exit_summary(cfg: CLIConfig) -> None:
    """Print the aligned Session/Continue summary after the TUI exits."""
    import asyncio

    from soothe_cli.cli.execution.launcher import get_last_app_result

    result = get_last_app_result()
    if result is None or not result.loop_id:
        return

    topic = asyncio.run(_fetch_session_topic(cfg, result.loop_id)) or "Untitled session"
    _echo_summary_row("Session", topic)
    _echo_summary_row("Continue", f"soothe loop resume {result.loop_id}")


def run_impl(
    prompt: str | None,
    resume_loop_id: str | None,
    no_tui: bool,  # noqa: FBT001
    *,
    tui_with_prompt: bool = False,
    mcp_config: str | None = None,
) -> None:
    """Core implementation for running Soothe agent.

    Args:
    prompt: Optional user message; non-empty prompt defaults to a headless
    one-shot run unless `tui_with_prompt` is set or a loop is being
    resumed (`resume_loop_id`).
    resume_loop_id: Existing loop id to attach to (optional)
    no_tui: Require headless mode (must include a non-empty prompt)
    tui_with_prompt: When True with a prompt, open the TUI instead of headless.
    mcp_config: Deprecated. MCP servers must be configured on the daemon;
    passing this flag only emits a warning.
    """
    startup_start = time.perf_counter()
    use_headless: bool | None = None

    try:
        cfg = load_config()

        # MCP servers are owned by the daemon config; CLI cannot merge them post-split.
        if mcp_config:
            typer.echo(
                "--mcp-config is ignored in the CLI; configure MCP servers on the daemon "
                f"(~/.soothe/config). Requested file: {mcp_config}",
                err=True,
            )
        log_level = resolve_cli_log_level(logging_level=cfg.logging_level)
        log_file = Path(SOOTHE_HOME) / "logs" / "cli.log"
        setup_logging(
            log_level,
            log_file=log_file,
            tui_debug=bool(getattr(cfg, "tui_debug", False)),
        )

        # PostgreSQL availability check (requires daemon-side config)
        if hasattr(cfg, "protocols") and hasattr(cfg.protocols, "durability"):
            checkpointer = getattr(cfg.protocols.durability, "checkpointer", None)
            if checkpointer == "postgresql":
                logger.info("PostgreSQL checkpointer configured; ensure server is running.")

        startup_elapsed_ms = (time.perf_counter() - startup_start) * 1000
        logger.info("[Startup] ✓ Ready (%.1fms)", startup_elapsed_ms)

        run_start = time.perf_counter()

        has_prompt = bool(prompt and str(prompt).strip())
        attaching_loop = bool(resume_loop_id and str(resume_loop_id).strip())

        if tui_with_prompt and has_prompt:
            use_headless = False
        elif no_tui and not has_prompt:
            typer.echo(
                "Error: --no-tui requires a non-empty --prompt (-p).",
                err=True,
            )
            sys.exit(1)
        elif no_tui:
            use_headless = True
        else:
            use_headless = has_prompt and not attaching_loop

        if use_headless:
            run_headless(
                cfg,
                str(prompt).strip(),
                resume_loop_id=resume_loop_id,
            )
        else:
            run_tui(cfg, resume_loop_id=resume_loop_id, initial_prompt=prompt)

        run_elapsed_s = time.perf_counter() - run_start
        _echo_summary_row("Running", f"{run_elapsed_s:.2f}s")

        if use_headless is False:
            _echo_exit_summary(cfg)

    except KeyboardInterrupt:
        typer.echo("\nInterrupted. (daemon query cancelled)")
        if use_headless is False:
            _echo_exit_summary(cfg)
        sys.exit(130)
    except Exception as e:
        logger.exception("CLI run error")
        from soothe_client.utils import format_cli_error

        typer.echo(f"Error: {format_cli_error(e)}", err=True)
        sys.exit(1)
