"""Compatibility tests for the soothe-nano delete backup kwarg contract."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain.tools.tool_node import ToolCallRequest
from soothe_deepagents.backends.filesystem import FilesystemBackend
from soothe_nano.middleware.filesystem import SootheFilesystemMiddleware


@dataclass
class _StubRuntime:
    config: dict[str, Any]


def _delete_request(args: dict[str, Any]) -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={"name": "delete", "args": args, "id": "tc1", "type": "tool_call"},
        tool=None,
        state={},
        runtime=_StubRuntime({"configurable": {}}),
    )


def _captured_args(middleware: SootheFilesystemMiddleware, args: dict[str, Any]) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def handler(request: ToolCallRequest) -> None:
        captured.update(request.tool_call["args"])  # type: ignore[index]

    middleware.wrap_tool_call(_delete_request(args), handler)  # type: ignore[arg-type]
    return captured


def test_nano_injects_backup_enabled_default(tmp_path: Path) -> None:
    """Host callers relying on backup_enabled get the matching backup kwarg."""
    middleware = SootheFilesystemMiddleware(
        backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=False),
        backup_enabled=True,
    )
    injected = _captured_args(middleware, {"file_path": "/example.txt"})
    assert injected["backup"] is True
    assert injected["backup_dir"].endswith(".soothe/backups")


def test_nano_honors_backup_enabled_false_and_explicit_override(tmp_path: Path) -> None:
    """backup_enabled=False injects False; explicit backup always wins."""
    middleware = SootheFilesystemMiddleware(
        backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=False),
        backup_enabled=False,
    )
    assert _captured_args(middleware, {"file_path": "/example.txt"})["backup"] is False
    assert (
        _captured_args(middleware, {"file_path": "/example.txt", "backup": True})["backup"] is True
    )
