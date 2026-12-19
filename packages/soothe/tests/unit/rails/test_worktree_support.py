"""_worktree_support: the single owner of the worktree gate."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from soothe.context.engine import ContextEngine
from soothe.rails.builtins_exec import RailBuiltinExecutor


def test_worktree_support_requires_enabled_flag_and_git_repo(tmp_path: Path) -> None:
    """Enabled jobs work only with a real git repo; every other case is false."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    plain = tmp_path / "plain"
    plain.mkdir()

    executor = RailBuiltinExecutor(ContextEngine())
    enabled = SimpleNamespace(worktrees_enabled=True)
    disabled = SimpleNamespace(worktrees_enabled=False)

    assert executor._worktree_support(enabled, repo) is True
    assert executor._worktree_support(disabled, repo) is False
    assert executor._worktree_support(enabled, plain) is False
    assert executor._worktree_support(enabled, None) is False
