from __future__ import annotations

from pathlib import Path

import pytest

from gitgatekeeper.git import GitError, find_repository_root, is_git_repository
from gitgatekeeper.git import repository as repo_module

from .conftest import RepoFactory


def test_root_of_repository(make_repo: RepoFactory) -> None:
    repo = make_repo("proj")
    assert find_repository_root(repo) == repo


def test_root_from_subdirectory(make_repo: RepoFactory) -> None:
    repo = make_repo("proj")
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    assert find_repository_root(sub) == repo


def test_plain_directory_is_not_repository(tmp_path: Path) -> None:
    assert find_repository_root(tmp_path) is None
    assert not is_git_repository(tmp_path)


def test_nonexistent_path_is_not_repository(tmp_path: Path) -> None:
    assert find_repository_root(tmp_path / "ghost") is None


def test_file_path_is_not_repository(make_repo: RepoFactory) -> None:
    repo = make_repo("proj")
    file = repo / "f.txt"
    file.write_text("x")
    assert find_repository_root(file) is None


def test_missing_git_binary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(GitError, match="not found"):
        find_repository_root(tmp_path)


def test_git_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import subprocess

    def boom(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=1)

    monkeypatch.setattr(repo_module.subprocess, "run", boom)
    with pytest.raises(GitError, match="timed out"):
        find_repository_root(tmp_path)
