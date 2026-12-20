"""Tests for host-injected daemon kill_process guards."""

from __future__ import annotations

from pathlib import Path

from soothe_nano.toolkits.shell import (
    _protected_kill_refusal,
    clear_protected_kill_hooks,
)

from soothe.security.daemon_kill_guards import (
    PRODUCTION_DAEMON_WS_PORT,
    daemon_protected_kill_refusal,
    ensure_daemon_kill_guards_installed,
)


def test_daemon_protected_kill_refusal_soothed_pidfile(tmp_path: Path, monkeypatch) -> None:
    pid_file = tmp_path / "soothed.pid"
    pid_file.write_text("424242\n", encoding="utf-8")
    monkeypatch.setattr("soothe.security.daemon_kill_guards.SOOTHE_HOME", tmp_path)

    msg = daemon_protected_kill_refusal(424242)
    assert msg is not None
    assert "soothed.pid" in msg


def test_daemon_protected_kill_refusal_ws_listener(monkeypatch) -> None:
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._soothed_pid_from_pidfile",
        lambda: None,
    )
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._pid_listening_on_port",
        lambda _port: 55555,
    )
    msg = daemon_protected_kill_refusal(55555)
    assert msg is not None
    assert str(PRODUCTION_DAEMON_WS_PORT) in msg


def test_daemon_protected_kill_refusal_non_default_port(monkeypatch) -> None:
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._soothed_pid_from_pidfile",
        lambda: None,
    )
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._pid_listening_on_port",
        lambda port: 55555 if port == 9999 else None,
    )
    assert daemon_protected_kill_refusal(55555) is None
    msg = daemon_protected_kill_refusal(55555, port=9999)
    assert msg is not None
    assert "9999" in msg


def test_ensure_daemon_kill_guards_installed_wires_nano_hook(monkeypatch) -> None:
    clear_protected_kill_hooks()
    # Reset install flag so ensure runs again
    monkeypatch.setattr("soothe.security.daemon_kill_guards._installed", False)
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._soothed_pid_from_pidfile",
        lambda: 777,
    )
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._pid_listening_on_port",
        lambda _port: None,
    )

    ensure_daemon_kill_guards_installed()
    ensure_daemon_kill_guards_installed()
    try:
        msg = _protected_kill_refusal(777)
        assert msg is not None
        assert "soothed.pid" in msg
    finally:
        clear_protected_kill_hooks()
        monkeypatch.setattr("soothe.security.daemon_kill_guards._installed", False)


def test_ensure_daemon_kill_guards_installed_updates_effective_port(monkeypatch) -> None:
    """A later configured port wins without registering a second hook."""
    from soothe_nano.toolkits import shell

    clear_protected_kill_hooks()
    monkeypatch.setattr("soothe.security.daemon_kill_guards._installed", False)
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._soothed_pid_from_pidfile",
        lambda: None,
    )
    probed: list[int] = []

    def _listener(port: int) -> int | None:
        probed.append(port)
        return 55555 if port == 9999 else None

    monkeypatch.setattr("soothe.security.daemon_kill_guards._pid_listening_on_port", _listener)

    ensure_daemon_kill_guards_installed()
    assert len(shell._protected_kill_hooks) == 1
    ensure_daemon_kill_guards_installed(port=9999)
    try:
        assert len(shell._protected_kill_hooks) == 1
        msg = _protected_kill_refusal(55555)
        assert msg is not None
        assert "9999" in msg
        assert probed == [9999]
    finally:
        clear_protected_kill_hooks()
        monkeypatch.setattr("soothe.security.daemon_kill_guards._installed", False)
        ensure_daemon_kill_guards_installed()


def test_ensure_daemon_kill_guards_installed_keeps_configured_port(
    monkeypatch,
) -> None:
    """A later default-port install must not downgrade the daemon's port."""
    from soothe_nano.toolkits import shell

    clear_protected_kill_hooks()
    monkeypatch.setattr("soothe.security.daemon_kill_guards._installed", False)
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._soothed_pid_from_pidfile",
        lambda: None,
    )
    probed: list[int] = []

    def _listener(port: int) -> int | None:
        probed.append(port)
        return 55555 if port == 9999 else None

    monkeypatch.setattr("soothe.security.daemon_kill_guards._pid_listening_on_port", _listener)

    # Real startup order: daemon installs its configured port, then the agent
    # builder installs without a port.
    ensure_daemon_kill_guards_installed(port=9999)
    ensure_daemon_kill_guards_installed()
    try:
        assert len(shell._protected_kill_hooks) == 1
        msg = _protected_kill_refusal(55555)
        assert msg is not None
        assert "9999" in msg
        assert probed == [9999]
    finally:
        clear_protected_kill_hooks()
        monkeypatch.setattr("soothe.security.daemon_kill_guards._installed", False)


def test_shell_kill_of_daemon_pid_denied_via_operation_security(monkeypatch) -> None:
    """``run_command: kill <daemon-pid>`` must hit the same host guard as kill_process."""
    from soothe_nano.protocols.operation_security import (
        OperationSecurityContext,
        OperationSecurityRequest,
    )
    from soothe_nano.security.operation_guard import WorkspaceToolOperationSecurity

    clear_protected_kill_hooks()
    monkeypatch.setattr("soothe.security.daemon_kill_guards._installed", False)
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._soothed_pid_from_pidfile",
        lambda: 37903,
    )
    monkeypatch.setattr(
        "soothe.security.daemon_kill_guards._pid_listening_on_port",
        lambda _port: 37903,
    )
    ensure_daemon_kill_guards_installed()
    try:
        decision = WorkspaceToolOperationSecurity().evaluate(
            OperationSecurityRequest(
                action_type="tool_call",
                tool_name="run_command",
                tool_args={"command": "kill 37903"},
                operation_kind="shell_execute",
                command="kill 37903",
            ),
            OperationSecurityContext(workspace=None, security_config=None),
        )
        assert decision.verdict == "deny"
        assert decision.rule_id == "command.dangerous.kill_protected_pid"
        assert "37903" in (decision.reason or "")
    finally:
        clear_protected_kill_hooks()
        monkeypatch.setattr("soothe.security.daemon_kill_guards._installed", False)
