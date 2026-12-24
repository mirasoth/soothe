"""CLI-specific configuration class (Phase 3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from soothe_client.paths import SOOTHE_HOME


@dataclass
class CLIConfig:
    """Minimal CLI config for daemon connection.

    Full config available via daemon RPC when needed.
    CLI package can be installed independently without full SootheConfig.

    Values are supplied via global CLI flags on the root `soothe` command.
    """

    # WebSocket connection
    daemon_host: str = "127.0.0.1"
    daemon_port: int = 8765

    # logging_level: DEBUG/INFO/… for ~/.soothe/logs/cli.log; None = default INFO.
    logging_level: str | None = None

    # TUI rendering options
    render_markdown: bool = True
    """Render assistant messages as Markdown in TUI (default True)."""

    show_sprite: bool = True
    """Show the animated slime duet on the thinking row (default True).

    Set by `--sprite`/`--no-sprite`; `SOOTHE_CLI_SHOW_SPRITE` applies when
    no flag is passed.
    """

    markdown_theme: str = "match-app"
    """Markdown appearance preset (``match-app``, ``langchain``, ``standard``, …)."""

    tui_debug: bool = False
    """Emit structured TUI trace logs (logger `soothe.ux.tui.trace`).

    `SOOTHE_TUI_DEBUG` env var overrides this (see
    :func:`soothe_cli._env_vars.env_flag_enabled`).
    """

    # Plan panel visibility preference
    plan_panel_default_visible: bool = False
    """When True, auto-show the in-flow plan panel while a goal is executing and
    hide it when the goal completes. Default False (hidden; Ctrl+t to open)."""

    # Output streaming overrides (RFC-614)
    output_streaming_enabled: bool | None = None
    """Override daemon streaming enabled setting."""

    output_streaming_mode: str | None = None
    """Override daemon streaming mode: 'streaming' or 'batch'."""

    # Composer mode (Auto / Plan). Auto maps to RFC-622 clarification_mode=auto;
    # Plan sets interaction_mode=plan (read-only plan graph).
    clarification_mode: str | None = None
    """'auto' or 'plan'. None = seed from daemon default_mode."""

    # Resume behavior: when the launcher finds an active loop on startup,
    # auto-resume it (True) or prompt the user (False, default).
    auto_resume: bool = False
    """Auto-resume active loops on CLI startup without prompting (default: prompt)."""

    # Paths
    soothe_home: Path = field(default_factory=lambda: Path(SOOTHE_HOME))

    def websocket_url(self) -> str:
        """Construct WebSocket URL for daemon connection."""
        return f"ws://{self.daemon_host}:{self.daemon_port}"
