"""`gitgatekeeper undo`: take back GitGatekeeper's last commit safely."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gitgatekeeper.cli import main as cli
from gitgatekeeper.cli.main import app
from gitgatekeeper.config import AppConfig, ProjectConfig, save_config
from gitgatekeeper.core import RepositoryLock
from gitgatekeeper.core.service import history_path
from gitgatekeeper.core.undo import UndoError, undo_commit
from gitgatekeeper.storage import HistoryStore
from gitgatekeeper.storage import database as database_module

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write

runner = CliRunner()


@pytest.fixture(autouse=True)
def _wide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.console, "width", 220)


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    path = make_repo("app")
    git(path, "checkout", "-q", "-b", "work")
    write(path, "a.txt", "one\n")
    commit_all(path, "base")
    return path


def make_commit(repo: Path, name: str = "b.txt", text: str = "two\n") -> str:
    write(repo, name, text)
    commit_all(repo, "feat: add b")
    return head(repo)


def undo(repo: Path, oid: str, tmp_path: Path):  # noqa: ANN201
    return undo_commit(repo, oid, lock_dir=tmp_path / "locks")


# -- the engine --------------------------------------------------------
def test_undo_moves_the_branch_and_keeps_every_file(repo: Path, tmp_path: Path) -> None:
    base = head(repo)
    oid = make_commit(repo)
    write(repo, "a.txt", "one\nmore\n")  # unstaged edit made after the commit
    result = undo(repo, oid, tmp_path)
    assert (result.oid, result.parent) == (oid, base)
    assert head(repo) == base
    assert (repo / "b.txt").read_text() == "two\n"  # the committed file is still here
    assert (repo / "a.txt").read_text() == "one\nmore\n"  # and so is the later edit
    status = git(repo, "status", "--porcelain").stdout.splitlines()
    assert sorted(status) == [" M a.txt", "?? b.txt"]  # nothing staged


def test_the_undone_commit_can_be_put_back(repo: Path, tmp_path: Path) -> None:
    oid = make_commit(repo)
    undo(repo, oid, tmp_path)
    git(repo, "reset", oid[:8])
    assert head(repo) == oid
    assert git(repo, "status", "--porcelain").stdout == ""


def test_refuses_when_newer_commits_sit_on_top(repo: Path, tmp_path: Path) -> None:
    oid = make_commit(repo)
    newer = make_commit(repo, "c.txt", "three\n")
    with pytest.raises(UndoError, match="no longer the latest"):
        undo(repo, oid, tmp_path)
    assert head(repo) == newer


def test_refuses_the_first_commit(make_repo: RepoFactory, tmp_path: Path) -> None:
    path = make_repo("root")
    write(path, "a.txt", "x\n")
    commit_all(path, "first")
    with pytest.raises(UndoError, match="first commit"):
        undo(path, head(path), tmp_path)


def test_refuses_a_merge_commit(repo: Path, tmp_path: Path) -> None:
    git(repo, "checkout", "-q", "-b", "side")
    write(repo, "s.txt", "s\n")
    commit_all(repo, "side")
    git(repo, "checkout", "-q", "work")
    write(repo, "w.txt", "w\n")
    commit_all(repo, "work")
    git(repo, "merge", "--no-ff", "-qm", "merge side", "side")
    with pytest.raises(UndoError, match="merge commit"):
        undo(repo, head(repo), tmp_path)


def test_refuses_and_keeps_what_the_user_staged(repo: Path, tmp_path: Path) -> None:
    oid = make_commit(repo)
    write(repo, "mine.txt", "mine\n")
    git(repo, "add", "mine.txt")
    with pytest.raises(UndoError, match="staged"):
        undo(repo, oid, tmp_path)
    assert head(repo) == oid
    assert "A  mine.txt" in git(repo, "status", "--porcelain").stdout


def _remote(repo: Path, tmp_path: Path) -> None:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))


def test_refuses_a_commit_that_is_on_a_remote_branch(
    repo: Path, tmp_path: Path
) -> None:
    _remote(repo, tmp_path)
    oid = make_commit(repo)
    git(repo, "push", "-q", "origin", "work")
    with pytest.raises(UndoError, match="git revert"):
        undo(repo, oid, tmp_path)
    assert head(repo) == oid


def test_a_commit_not_pushed_yet_is_fine_with_a_remote(
    repo: Path, tmp_path: Path
) -> None:
    _remote(repo, tmp_path)
    git(repo, "push", "-q", "origin", "work")
    oid = make_commit(repo)
    assert undo(repo, oid, tmp_path).oid == oid


@pytest.mark.parametrize(
    ("marker", "text"),
    [
        ("MERGE_HEAD", "merge"),
        ("CHERRY_PICK_HEAD", "cherry"),
        ("index.lock", r"\(index\.lock exists\)"),
    ],
)
def test_refuses_while_git_is_busy(
    repo: Path, tmp_path: Path, marker: str, text: str
) -> None:
    oid = make_commit(repo)
    (repo / ".git" / marker).write_text(f"{oid}\n")
    with pytest.raises(UndoError, match=text):
        undo(repo, oid, tmp_path)
    assert head(repo) == oid


def test_refuses_a_rebase_in_progress(repo: Path, tmp_path: Path) -> None:
    oid = make_commit(repo)
    (repo / ".git" / "rebase-merge").mkdir()
    with pytest.raises(UndoError, match="in progress"):
        undo(repo, oid, tmp_path)


def test_refuses_a_missing_or_foreign_directory(tmp_path: Path) -> None:
    with pytest.raises(UndoError, match="not a Git repository"):
        undo(tmp_path / "gone", "a" * 40, tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(UndoError, match="not a Git repository"):
        undo(plain, "a" * 40, tmp_path)


def test_refuses_while_a_cycle_holds_the_repository(repo: Path, tmp_path: Path) -> None:
    oid = make_commit(repo)
    with RepositoryLock(tmp_path / "locks", repo):
        with pytest.raises(UndoError, match="cycle is running"):
            undo(repo, oid, tmp_path)
    assert head(repo) == oid


# -- storage -----------------------------------------------------------
@pytest.fixture
def store(tmp_path: Path) -> HistoryStore:
    return HistoryStore.open(tmp_path / "h.db")


def record(store: HistoryStore, repo: Path, oid: str, n: int = 1) -> int:
    assert store.add_commit(
        project="app",
        repo=repo,
        oid=oid,
        branch="work",
        type="feat",
        scope=None,
        subject=f"add b{n}",
        body="",
        confidence="high",
        files=["b.txt"],
        fingerprint=f"fp{n}",
    )
    found = [c for c in store.recent_commits("app") if c.oid == oid]
    return found[0].id


def test_mark_undone_hides_the_commit_from_last_and_unpushed(
    store: HistoryStore, repo: Path
) -> None:
    first = record(store, repo, "a" * 40, 1)
    second = record(store, repo, "b" * 40, 2)
    assert store.last_commit("app").id == second
    assert store.mark_undone(second) is True
    assert store.mark_undone(second) is False  # only once
    assert store.last_commit("app").id == first
    assert [c.id for c in store.unpushed_commits(repo)] == [first]
    shown = {c.id: c for c in store.recent_commits("app")}
    assert shown[second].undone and not shown[first].undone


def test_an_undone_change_set_is_not_committed_again(
    store: HistoryStore, repo: Path
) -> None:
    commit_id = record(store, repo, "a" * 40, 1)
    store.mark_undone(commit_id)
    assert store.has_fingerprint("fp1") is True


def test_a_version_2_database_gains_the_column_and_keeps_its_rows(
    tmp_path: Path,
) -> None:
    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    for version in (1, 2):
        for statement in database_module._MIGRATIONS[version]:
            connection.execute(statement)
    connection.execute("PRAGMA user_version = 2")
    connection.execute(
        "INSERT INTO commits (created_at, project, repo, oid, type, subject, "
        "confidence, files, fingerprint) VALUES ('t', 'p', '/r', 'o', 'feat', 's', "
        "'high', '[]', 'f')"
    )
    connection.commit()
    connection.close()
    old = HistoryStore.open(path)
    (kept,) = old.recent_commits()
    assert kept.oid == "o" and kept.undone_at is None


# -- the command -------------------------------------------------------
@pytest.fixture
def setup(tmp_path: Path, repo: Path):  # noqa: ANN201
    config = tmp_path / "cfg" / "projects.yaml"
    save_config(AppConfig(projects=[ProjectConfig(name="app", path=repo)]), config)
    state = tmp_path / "state"
    store = HistoryStore.open(history_path(state))
    args = ["--config", str(config), "--state-dir", str(state)]
    return args, store


def test_command_undoes_confirms_and_records(repo: Path, setup) -> None:  # noqa: ANN001
    args, store = setup
    base = head(repo)
    oid = make_commit(repo)
    record(store, repo, oid)
    result = runner.invoke(app, ["undo", "App", "--yes", *args])  # name is case-free
    assert result.exit_code == 0, result.output
    assert "Undone: feat: add b1" in result.output
    assert f"git reset {oid[:8]}" in result.output
    assert head(repo) == base
    assert (repo / "b.txt").exists()
    again = HistoryStore.open(store._db.path)
    assert again.last_commit("app") is None
    event = again.last_event("app")
    assert (event.kind, event.outcome, event.commit_oid) == ("commit", "undone", oid)
    shown = runner.invoke(app, ["history", "--state-dir", args[3]])
    assert "(undone)" in shown.output
    second = runner.invoke(app, ["undo", "app", "--yes", *args])
    assert second.exit_code == 1
    assert "no commit to undo" in second.output


def test_command_asks_first_and_no_changes_nothing(repo: Path, setup) -> None:  # noqa: ANN001
    args, store = setup
    oid = make_commit(repo)
    record(store, repo, oid)
    result = runner.invoke(app, ["undo", "app", *args], input="n\n")
    assert result.exit_code == 0
    assert "Nothing changed" in result.output
    assert head(repo) == oid
    assert store.last_commit("app") is not None
    yes = runner.invoke(app, ["undo", "app", *args], input="y\n")
    assert yes.exit_code == 0 and head(repo) != oid


def test_command_default_answer_is_no(repo: Path, setup) -> None:  # noqa: ANN001
    args, store = setup
    oid = make_commit(repo)
    record(store, repo, oid)
    result = runner.invoke(app, ["undo", "app", *args], input="\n")
    assert "Nothing changed" in result.output
    assert head(repo) == oid


def test_command_refuses_a_pushed_commit_with_the_revert_hint(
    repo: Path,
    setup,  # noqa: ANN001
) -> None:
    args, store = setup
    oid = make_commit(repo)
    record(store, repo, oid)
    store.mark_pushed(repo, [oid], remote="origin", ref="work")
    result = runner.invoke(app, ["undo", "app", "--yes", *args])
    assert result.exit_code == 1
    assert "git revert" in result.output
    assert head(repo) == oid


def test_command_reports_git_refusals(repo: Path, setup) -> None:  # noqa: ANN001
    args, store = setup
    oid = make_commit(repo)
    record(store, repo, oid)
    make_commit(repo, "c.txt", "x\n")
    result = runner.invoke(app, ["undo", "app", "--yes", *args])
    assert result.exit_code == 1
    assert "no longer the latest" in result.output
    assert store.last_commit("app") is not None  # still recorded as live


def test_command_unknown_project_and_empty_history(setup) -> None:  # noqa: ANN001
    args, _ = setup
    bad = runner.invoke(app, ["undo", "nope", "--yes", *args])
    assert bad.exit_code == 1
    empty = runner.invoke(app, ["undo", "app", "--yes", *args])
    assert empty.exit_code == 1
    assert "no commit to undo" in empty.output
