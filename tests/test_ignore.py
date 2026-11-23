from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gitgatekeeper.git import GitError, find_ignored

from .conftest import RepoFactory, run_git


def test_empty_input(make_repo: RepoFactory) -> None:
    assert find_ignored(make_repo("r"), []) == set()


def test_basic_rules_and_negation(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    (repo / ".gitignore").write_text("*.log\n!keep.log\nsecrets/\n")
    result = find_ignored(
        repo, ["a.log", "keep.log", "src/b.log", "secrets/", "src/app.py"]
    )
    assert result == {"a.log", "src/b.log", "secrets/"}


def test_nested_gitignore(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    (repo / "sub").mkdir()
    (repo / "sub" / ".gitignore").write_text("local.txt\n")
    assert find_ignored(repo, ["sub/local.txt", "local.txt"]) == {"sub/local.txt"}


def test_info_exclude(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    (repo / ".git" / "info" / "exclude").write_text("mine.txt\n")
    assert find_ignored(repo, ["mine.txt"]) == {"mine.txt"}


def test_tracked_files_are_never_ignored(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    (repo / "t.log").write_text("x")
    run_git(repo, "add", "t.log")
    run_git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    (repo / ".gitignore").write_text("*.log\n")
    assert find_ignored(repo, ["t.log", "u.log"]) == {"u.log"}


def test_deleted_and_odd_names(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    (repo / ".gitignore").write_text("*.log\n")
    names = ["gone.log", "with space.log", "ação.log", "ok.py"]
    assert find_ignored(repo, names) == {"gone.log", "with space.log", "ação.log"}


def test_outside_repository_raises(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitError, match="check-ignore failed"):
        find_ignored(plain, ["a"])


def test_does_not_modify_repository(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    (repo / ".gitignore").write_text("*.log\n")
    before = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
    ).stdout
    find_ignored(repo, ["a.log"])
    after = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert before == after
