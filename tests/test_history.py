from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from gitgatekeeper.storage import HistoryStore, StorageError

OID = "a" * 40


class Ticking:
    """A clock that advances one minute per call."""

    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(minutes=1)
        return self.now


@pytest.fixture
def store(tmp_path: Path) -> HistoryStore:
    return HistoryStore.open(tmp_path / "h.db", clock=Ticking())


def add(store: HistoryStore, n: int = 1, **overrides: object) -> bool:
    fields: dict[str, object] = {
        "project": "app",
        "repo": "/repos/app",
        "oid": f"{n:040x}",
        "branch": "main",
        "type": "feat",
        "scope": "core",
        "subject": f"add thing {n}",
        "body": "- added a.py (+1/-0)",
        "confidence": "high",
        "files": ["b.py", "a.py"],
        "fingerprint": f"fp{n}",
    }
    fields.update(overrides)
    return store.add_commit(**fields)  # type: ignore[arg-type]


def test_commit_round_trip(store: HistoryStore) -> None:
    assert add(store, 1, files=["z.py", "açaí ✓.txt", "a b.py"])
    (record,) = store.recent_commits()
    assert (record.project, record.repo, record.oid) == (
        "app",
        "/repos/app",
        f"{1:040x}",
    )
    assert (record.branch, record.type, record.scope) == ("main", "feat", "core")
    assert record.header == "feat(core): add thing 1"
    assert record.files == ("a b.py", "açaí ✓.txt", "z.py")  # sorted, unicode intact
    assert record.created_at == "2026-01-01T12:01:00+00:00"
    assert not record.pushed and record.pushed_at is None


def test_scope_and_branch_may_be_missing(store: HistoryStore) -> None:
    add(store, scope=None, branch=None)
    (record,) = store.recent_commits()
    assert record.header == "feat: add thing 1" and record.branch is None


def test_newest_first_with_filters_and_limit(store: HistoryStore) -> None:
    add(store, 1, project="a")
    add(store, 2, project="b")
    add(store, 3, project="a")
    assert [c.subject for c in store.recent_commits()] == [
        "add thing 3",
        "add thing 2",
        "add thing 1",
    ]
    assert [c.subject for c in store.recent_commits("a")] == [
        "add thing 3",
        "add thing 1",
    ]
    assert len(store.recent_commits(limit=2)) == 2
    assert store.recent_commits("nobody") == []
    assert store.last_commit("b").subject == "add thing 2"  # type: ignore[union-attr]
    assert store.last_commit("nobody") is None


@pytest.mark.parametrize("limit", [0, -1])
def test_invalid_limits(store: HistoryStore, limit: int) -> None:
    with pytest.raises(ValueError):
        store.recent_commits(limit=limit)
    with pytest.raises(ValueError):
        store.recent_events(limit=limit)


def test_timezone_aware_clock_is_stored_as_utc(tmp_path: Path) -> None:
    clock = lambda: datetime(2026, 5, 1, 9, 0, tzinfo=timezone(timedelta(hours=-3)))  # noqa: E731
    store = HistoryStore.open(tmp_path / "h.db", clock=clock)
    add(store)
    assert store.recent_commits()[0].created_at == "2026-05-01T12:00:00+00:00"


def test_duplicate_oid_or_fingerprint_is_ignored_not_an_error(
    store: HistoryStore,
) -> None:
    assert add(store, 1)
    assert not add(store, 1)  # same oid
    assert not add(store, 2, fingerprint="fp1")  # same change set, same repo
    assert add(store, 3, repo="/repos/other", fingerprint="fp1")  # another repo
    assert len(store.recent_commits()) == 2


def test_ownership_and_fingerprint_lookups(store: HistoryStore) -> None:
    add(store, 1)
    assert store.owns_commit(f"{1:040x}") and not store.owns_commit(OID)
    assert store.has_fingerprint("fp1") and not store.has_fingerprint("nope")


def test_mark_pushed(store: HistoryStore) -> None:
    for n in (1, 2, 3):
        add(store, n)
    assert len(store.unpushed_commits("/repos/app")) == 3

    updated = store.mark_pushed(
        "/repos/app",
        [f"{1:040x}", f"{2:040x}", OID],
        remote="origin",
        ref="refs/heads/main",
    )

    assert updated == 2  # the unknown oid is ignored
    assert [c.subject for c in store.unpushed_commits("/repos/app")] == ["add thing 3"]
    pushed = {c.oid: c for c in store.recent_commits()}[f"{1:040x}"]
    assert pushed.pushed and (pushed.push_remote, pushed.push_ref) == (
        "origin",
        "refs/heads/main",
    )
    first_stamp = pushed.pushed_at
    assert store.mark_pushed("/repos/app", [f"{1:040x}"], remote="x", ref="y") == 0
    assert {c.oid: c for c in store.recent_commits()}[
        f"{1:040x}"
    ].pushed_at == first_stamp


def test_mark_pushed_only_touches_the_given_repository(store: HistoryStore) -> None:
    add(store, 1)
    assert store.mark_pushed("/repos/other", [f"{1:040x}"], remote="o", ref="r") == 0
    assert len(store.unpushed_commits("/repos/app")) == 1


def test_events(store: HistoryStore) -> None:
    store.add_event(
        project="a", kind="commit", outcome="skipped", reason="blocked", detail="merge"
    )
    store.add_event(project="a", kind="push", outcome="pushed", commit_oid=OID)
    store.add_event(project="b", kind="commit", outcome="committed")

    assert [e.outcome for e in store.recent_events()] == [
        "committed",
        "pushed",
        "skipped",
    ]
    assert [e.outcome for e in store.recent_events("a")] == ["pushed", "skipped"]
    assert [e.outcome for e in store.recent_events(kind="commit")] == [
        "committed",
        "skipped",
    ]
    assert [e.kind for e in store.recent_events("a", kind="push")] == ["push"]
    skipped = store.recent_events("a", kind="commit")[0]
    assert (skipped.reason, skipped.detail, skipped.commit_oid) == (
        "blocked",
        "merge",
        None,
    )
    assert store.last_event("a", "push").commit_oid == OID  # type: ignore[union-attr]
    assert store.last_event("a").kind == "push"  # type: ignore[union-attr]
    assert store.last_event("zzz") is None


def test_long_details_are_truncated(store: HistoryStore) -> None:
    store.add_event(project="a", kind="commit", outcome="failed", detail="x" * 5000)
    detail = store.recent_events()[0].detail
    assert len(detail) == 1000 and detail.endswith("...")


def test_unknown_event_kind_is_rejected(store: HistoryStore) -> None:
    with pytest.raises(StorageError):
        store.add_event(project="a", kind="deploy", outcome="ok")


def test_prune_keeps_the_newest_events_and_all_commits(store: HistoryStore) -> None:
    add(store, 1)
    for i in range(10):
        store.add_event(project="a", kind="commit", outcome=f"o{i}")
    assert store.prune_events(keep=3) == 7
    assert [e.outcome for e in store.recent_events()] == ["o9", "o8", "o7"]
    assert len(store.recent_commits()) == 1
    assert store.prune_events(keep=0) == 3
    assert store.recent_events() == []
    with pytest.raises(ValueError):
        store.prune_events(keep=-1)


def test_hostile_text_is_stored_literally(store: HistoryStore) -> None:
    evil = "x'); DROP TABLE commits; --"
    add(store, 1, project=evil, subject=evil, files=[evil])
    store.add_event(project=evil, kind="commit", outcome=evil, detail=evil)
    assert store.recent_commits(evil)[0].subject == evil
    assert store.recent_events(evil)[0].detail == evil
    assert len(store.recent_commits()) == 1  # the table still exists


def test_unreadable_file_list_is_reported(store: HistoryStore, tmp_path: Path) -> None:
    import sqlite3

    add(store)
    with closing(sqlite3.connect(tmp_path / "h.db")) as connection:
        connection.execute("UPDATE commits SET files = 'not json'")
        connection.commit()
    with pytest.raises(StorageError, match="unreadable"):
        store.recent_commits()


def test_history_survives_reopening(tmp_path: Path) -> None:
    path = tmp_path / "h.db"
    first = HistoryStore.open(path)
    add(first)
    second = HistoryStore.open(path)
    assert len(second.recent_commits()) == 1
