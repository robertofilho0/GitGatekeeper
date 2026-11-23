"""Recorder + history with the real commit and push engines."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest

from gitgatekeeper.core import (
    CommitEngine,
    Outcome,
    PushEngine,
    PushOutcome,
    PushReason,
    Reason,
)
from gitgatekeeper.storage import HistoryRecorder, HistoryStore, StorageError
from gitgatekeeper.storage import recorder as recorder_module

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write

AWS = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
Pair = tuple[Path, Path]


@pytest.fixture
def pair(make_repo: RepoFactory, tmp_path: Path) -> Pair:
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True
    )
    repo = make_repo("work")
    git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    git(repo, "config", "user.name", "Dev Person")
    git(repo, "config", "user.email", "dev@example.com")
    write(repo, "base.txt", "base\n")
    commit_all(repo, "base")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "-u", "origin", "main")
    return repo, remote


@pytest.fixture
def store(tmp_path: Path) -> HistoryStore:
    return HistoryStore.open(tmp_path / "state" / "history.db")


@pytest.fixture
def recorder(store: HistoryStore) -> HistoryRecorder:
    return HistoryRecorder(store)


def commit_engine(tmp_path: Path, recorder: HistoryRecorder, **kw: Any) -> CommitEngine:
    return CommitEngine(
        lock_dir=tmp_path / "locks", is_duplicate=recorder.is_duplicate, **kw
    )


def push_engine(tmp_path: Path, recorder: HistoryRecorder) -> PushEngine:
    return PushEngine(lock_dir=tmp_path / "locks", owns_commit=recorder.owns_commit)


# -- recording commit cycles --
def test_a_commit_is_recorded_with_its_details(
    pair: Pair, tmp_path: Path, store: HistoryStore, recorder: HistoryRecorder
) -> None:
    repo, _ = pair
    write(repo, "src/pkg/core/engine.py", "def run():\n    return 1\n")
    write(repo, "src/pkg/core/helpers.py", "x = 1\n")

    result = commit_engine(tmp_path, recorder).run(repo)
    assert result.committed and recorder.record_commit("app", result)

    (record,) = store.recent_commits("app")
    assert record.oid == result.commit and record.repo == str(result.repo)
    assert record.branch == "main"
    assert record.header == result.message.header  # type: ignore[union-attr]
    assert record.files == tuple(sorted(result.files))
    assert record.fingerprint == result.fingerprint
    event = store.recent_events("app")[0]
    assert (event.kind, event.outcome, event.commit_oid) == (
        "commit",
        "committed",
        result.commit,
    )


def test_skipped_and_empty_cycles_are_events_without_commit_rows(
    pair: Pair, tmp_path: Path, store: HistoryStore, recorder: HistoryRecorder
) -> None:
    repo, _ = pair
    engine = commit_engine(tmp_path, recorder)
    assert recorder.record_commit("app", engine.run(repo))  # clean repository
    (repo / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n")
    write(repo, "a.py", "a = 1\n")
    assert recorder.record_commit("app", engine.run(repo))  # blocked

    assert store.recent_commits() == []
    outcomes = [(e.outcome, e.reason) for e in store.recent_events("app")]
    assert outcomes == [("skipped", "blocked"), ("nothing-to-commit", "no-changes")]


def test_secret_values_never_reach_the_database(
    pair: Pair, tmp_path: Path, store: HistoryStore, recorder: HistoryRecorder
) -> None:
    repo, _ = pair
    write(repo, "config.py", f"KEY = '{AWS}'\n")
    result = commit_engine(tmp_path, recorder).run(repo)
    assert result.reason is Reason.POSSIBLE_SECRET
    assert recorder.record_commit("app", result)

    event = store.recent_events("app")[0]
    assert event.reason == "possible-secret" and "aws-access-key" in event.detail
    raw = b"".join(
        p.read_bytes() for p in (tmp_path / "state").iterdir() if p.is_file()
    )
    assert AWS.encode() not in raw


# -- duplicate protection --
def test_an_undone_commit_is_not_silently_recreated(
    pair: Pair, tmp_path: Path, store: HistoryStore, recorder: HistoryRecorder
) -> None:
    """The user undoes a GitGatekeeper commit; the same change must not loop back in."""
    repo, _ = pair
    write(repo, "feature.py", "def feature():\n    return 1\n")
    engine = commit_engine(tmp_path, recorder)
    first = engine.run(repo)
    assert first.committed and recorder.record_commit("app", first)

    git(repo, "reset", "-q", "--soft", "HEAD~1")
    git(repo, "reset", "-q")  # the work is back in the working tree, unstaged
    before = git(repo, "rev-parse", "HEAD").stdout

    again = engine.run(repo)

    assert (again.outcome, again.reason) == (Outcome.SKIPPED, Reason.DUPLICATE)
    assert git(repo, "rev-parse", "HEAD").stdout == before
    assert git(repo, "diff", "--cached", "--name-only").stdout == ""


def test_without_the_history_the_same_change_would_be_committed_again(
    pair: Pair, tmp_path: Path
) -> None:
    repo, _ = pair
    write(repo, "feature.py", "def feature():\n    return 1\n")
    engine = CommitEngine(lock_dir=tmp_path / "locks")
    assert engine.run(repo).committed
    git(repo, "reset", "-q", "--soft", "HEAD~1")
    git(repo, "reset", "-q")
    assert engine.run(repo).committed  # control: this is what the history prevents


def test_a_genuinely_new_change_is_not_a_duplicate(
    pair: Pair, tmp_path: Path, recorder: HistoryRecorder
) -> None:
    repo, _ = pair
    engine = commit_engine(tmp_path, recorder)
    for name in ("one.py", "two.py"):
        write(repo, name, f"{name} = 1\n")
        result = engine.run(repo)
        assert result.committed and recorder.record_commit("app", result)


# -- ownership and pushing --
def test_recorded_commits_can_be_pushed_and_are_marked_published(
    pair: Pair, tmp_path: Path, store: HistoryStore, recorder: HistoryRecorder
) -> None:
    repo, remote = pair
    write(repo, "a.py", "a = 1\n")
    made = commit_engine(tmp_path, recorder).run(repo)
    recorder.record_commit("app", made)

    pushed = push_engine(tmp_path, recorder).run(repo)

    assert pushed.pushed, pushed.detail
    assert recorder.record_push("app", pushed)
    (record,) = store.recent_commits("app")
    assert record.pushed and (record.push_remote, record.push_ref) == (
        "origin",
        "refs/heads/main",
    )
    assert store.unpushed_commits(repo) == []
    event = store.recent_events("app", kind="push")[0]
    assert (event.outcome, event.commit_oid) == ("pushed", made.commit)


def test_the_users_own_commits_block_the_push(
    pair: Pair, tmp_path: Path, store: HistoryStore, recorder: HistoryRecorder
) -> None:
    repo, remote = pair
    write(repo, "mine.py", "mine = 1\n")
    commit_all(repo, "my own work in progress")  # not made by GitGatekeeper
    write(repo, "a.py", "a = 1\n")
    made = commit_engine(tmp_path, recorder).run(repo)
    recorder.record_commit("app", made)

    result = push_engine(tmp_path, recorder).run(repo)

    assert (result.outcome, result.reason) == (
        PushOutcome.SKIPPED,
        PushReason.FOREIGN_COMMITS,
    )
    assert recorder.record_push("app", result)
    assert store.unpushed_commits(repo)  # still unpublished
    remote_head = git(remote, "rev-parse", "main").stdout.strip()
    assert remote_head != made.commit


def test_a_commit_that_was_never_recorded_is_not_published(
    pair: Pair, tmp_path: Path, recorder: HistoryRecorder
) -> None:
    """Crash between `git commit` and the database write: fail safe."""
    repo, _ = pair
    write(repo, "a.py", "a = 1\n")
    assert commit_engine(tmp_path, recorder).run(repo).committed  # never recorded
    result = push_engine(tmp_path, recorder).run(repo)
    assert result.reason is PushReason.FOREIGN_COMMITS


def test_failed_push_details_are_recorded_without_credentials(
    pair: Pair, tmp_path: Path, store: HistoryStore, recorder: HistoryRecorder
) -> None:
    repo, _ = pair
    git(
        repo, "remote", "set-url", "origin", "http://alice:t0p-s3cret@127.0.0.1:9/x.git"
    )
    write(repo, "a.py", "a = 1\n")
    recorder.record_commit("app", commit_engine(tmp_path, recorder).run(repo))
    result = push_engine(tmp_path, recorder).run(repo)
    assert result.outcome is PushOutcome.FAILED
    assert recorder.record_push("app", result)
    event = store.recent_events("app", kind="push")[0]
    assert event.outcome == "failed" and "t0p-s3cret" not in event.detail


# -- a broken database must not break the work, nor widen what is allowed --
class BrokenStore:
    def __getattr__(self, name: str) -> Any:
        def fail(*args: Any, **kwargs: Any) -> Any:
            raise StorageError(f"{name}: database is gone")

        return fail


def test_recording_failures_are_contained_and_logged(
    pair: Pair, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo, _ = pair
    recorder = HistoryRecorder(BrokenStore())  # type: ignore[arg-type]
    write(repo, "a.py", "a = 1\n")
    made = commit_engine(tmp_path, recorder).run(repo)

    with caplog.at_level(logging.ERROR):
        assert recorder.record_commit("app", made) is False
        assert (
            recorder.record_push("app", push_engine(tmp_path, recorder).run(repo))
            is False
        )
    assert "could not record" in caplog.text


def test_with_a_broken_database_commits_still_happen(
    pair: Pair, tmp_path: Path
) -> None:
    repo, _ = pair
    recorder = HistoryRecorder(BrokenStore())  # type: ignore[arg-type]
    assert recorder.is_duplicate("anything") is False
    write(repo, "a.py", "a = 1\n")
    assert commit_engine(tmp_path, recorder).run(repo).committed


def test_with_a_broken_database_nothing_is_published(
    pair: Pair, tmp_path: Path
) -> None:
    repo, remote = pair
    recorder = HistoryRecorder(BrokenStore())  # type: ignore[arg-type]
    assert recorder.owns_commit("a" * 40) is False
    write(repo, "a.py", "a = 1\n")
    commit_engine(tmp_path, recorder).run(repo)
    result = push_engine(tmp_path, recorder).run(repo)
    assert result.reason is PushReason.FOREIGN_COMMITS
    assert (
        git(remote, "rev-parse", "main").stdout.strip()
        != git(repo, "rev-parse", "HEAD").stdout.strip()
    )


# -- retention --
def test_old_events_are_pruned_automatically(
    pair: Pair, tmp_path: Path, store: HistoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recorder_module, "PRUNE_EVERY", 5)
    recorder = HistoryRecorder(store, keep_events=3)
    repo, _ = pair
    engine = CommitEngine(lock_dir=tmp_path / "locks")
    for _ in range(12):
        assert recorder.record_commit("app", engine.run(repo))  # "nothing to commit"
    assert len(store.recent_events(limit=100)) <= 3 + 4
