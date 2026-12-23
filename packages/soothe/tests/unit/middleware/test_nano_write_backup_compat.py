"""Compatibility tests for the soothe-nano write/edit backup kwarg contract.

`CompositeBackend` forwards `backup=` unconditionally to the wrapped host
backend; the workspace-aware backend chain must accept it or every host
write_file/edit_file/edit_lines call raises TypeError. Pins the floor
`soothe-nano>=2.2.3`.
"""

from __future__ import annotations

from pathlib import Path

from soothe_deepagents.backends.composite import CompositeBackend
from soothe_nano.workspace.workspace_filesystem import WorkspaceAwareBackend


def test_workspace_backend_accepts_backup_kwarg(tmp_path: Path) -> None:
    """write/awrite/edit/aedit accept `backup` without TypeError."""
    backend = WorkspaceAwareBackend(default_root_dir=tmp_path, virtual_mode=False)
    (tmp_path / "a.txt").write_text("x = 1\n", encoding="utf-8")

    assert backend.write("a.txt", "x = 2\n", backup=False).error is None
    assert backend.edit("a.txt", "x = 2", "x = 3", backup=True).error is None
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x = 3\n"


async def test_workspace_backend_async_accepts_backup_kwarg(tmp_path: Path) -> None:
    """Async twins accept `backup` without TypeError."""
    backend = WorkspaceAwareBackend(default_root_dir=tmp_path, virtual_mode=False)

    assert (await backend.awrite("b.txt", "y = 1\n", backup=False)).error is None
    assert (
        await backend.aedit("b.txt", "y = 1", "y = 2", replace_all=False, backup=True)
    ).error is None
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "y = 2\n"


def test_composite_wrapped_backend_roundtrip(tmp_path: Path) -> None:
    """The artifacts-root CompositeBackend wrap keeps host writes working."""
    backend = WorkspaceAwareBackend(default_root_dir=tmp_path, virtual_mode=False)
    wrapped = CompositeBackend(default=backend, routes={}, artifacts_root="/.soothe")

    res = wrapped.write("c.txt", "z = 1\n", backup=False)
    assert res.error is None
    assert (tmp_path / "c.txt").read_text(encoding="utf-8") == "z = 1\n"
