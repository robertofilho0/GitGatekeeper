"""End to end: real staged changes -> diff -> commit message."""

from __future__ import annotations

from pathlib import Path

from gitgatekeeper.git import read_staged_diff
from gitgatekeeper.intelligence import (
    CommitType,
    generate_commit_message,
    validate_message,
)

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write


def message_for(repo: Path):
    return generate_commit_message(read_staged_diff(repo))


def test_new_module_with_tests_and_docs(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "src/pkg/engine/core.py", "def run():\n    return 1\n")
    write(repo, "tests/test_core.py", "def test_run():\n    pass\n")
    write(repo, "README.md", "# project\n")
    git(repo, "add", "-A")
    message = message_for(repo)
    assert message.type is CommitType.FEAT
    assert message.header == "feat(engine): add core"
    assert validate_message(message.text) == []
    assert "tests/test_core.py" in message.body


def test_secret_never_reaches_the_message(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "src/pkg/app.py", "x = 1\n")
    write(repo, ".env", "TOKEN=ultra-secret-value\n")
    git(repo, "add", "-f", "-A")
    message = message_for(repo)
    assert "ultra-secret-value" not in message.text
    assert "ultra-secret-value" not in " ".join(message.reasons)


def test_fix_commit(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "src/pkg/parse.py", "def parse(x):\n    return x\n")
    commit_all(repo, "base")
    write(
        repo,
        "src/pkg/parse.py",
        "def parse(x):\n    # fix crash on None\n    return x or ''\n",
    )
    git(repo, "add", "-A")
    assert message_for(repo).type is CommitType.FIX


def test_pure_move(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "src/pkg/a/util.py", "".join(f"line {i}\n" for i in range(30)))
    commit_all(repo, "base")
    (repo / "src/pkg/b").mkdir()
    git(repo, "mv", "src/pkg/a/util.py", "src/pkg/b/util.py")
    message = message_for(repo)
    assert message.type is CommitType.REFACTOR
    assert message.subject == "move util.py"


def test_docs_only_change(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "README.md", "one\n")
    commit_all(repo, "base")
    write(repo, "README.md", "one\ntwo\n")
    git(repo, "add", "-A")
    assert message_for(repo).header == "docs: update README.md"
