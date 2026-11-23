from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

import pytest

from gitgatekeeper.storage import database as database_module
from gitgatekeeper.storage.database import SCHEMA_VERSION, Database, StorageError


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "state" / "history.db")
    database.initialize()
    return database


def test_initialize_creates_a_private_versioned_database(db: Database) -> None:
    assert stat.S_IMODE(db.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(db.path.parent.stat().st_mode) == 0o700
    with db.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {"commits", "events"} <= tables


def test_initialize_is_idempotent_and_keeps_data(db: Database) -> None:
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO events (created_at, project, kind, outcome) "
            "VALUES ('t', 'p', 'commit', 'ok')"
        )
    db.initialize()
    with db.connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_existing_file_permissions_are_not_loosened(tmp_path: Path) -> None:
    path = tmp_path / "h.db"
    Database(path).initialize()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_database_from_a_newer_version_is_refused_untouched(db: Database) -> None:
    with db.connection() as connection:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
    with pytest.raises(StorageError, match="newer GitGatekeeper"):
        db.initialize()
    with db.connection() as connection:
        assert (
            connection.execute("PRAGMA user_version").fetchone()[0]
            == SCHEMA_VERSION + 5
        )


def test_a_file_that_is_not_a_database_is_reported_not_deleted(tmp_path: Path) -> None:
    path = tmp_path / "history.db"
    path.write_bytes(b"this is definitely not sqlite " * 40)
    with pytest.raises(StorageError, match="move it aside"):
        Database(path).initialize()
    assert path.read_bytes().startswith(b"this is definitely")


def test_a_damaged_database_is_reported_not_repaired(db: Database) -> None:
    with db.transaction() as connection:
        for i in range(500):
            connection.execute(
                "INSERT INTO events (created_at, project, kind, outcome, detail) "
                "VALUES ('t', 'p', 'commit', 'ok', ?)",
                ("x" * 200 + str(i),),
            )
    with db.connection() as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    raw = bytearray(db.path.read_bytes())
    for offset in range(4096 * 2, len(raw) - 64, 4096):  # trash interior pages
        raw[offset : offset + 64] = os.urandom(64)
    db.path.write_bytes(bytes(raw))
    with pytest.raises(StorageError):
        db.initialize()


def test_transaction_commits_on_success_and_rolls_back_on_error(db: Database) -> None:
    insert = (
        "INSERT INTO events (created_at, project, kind, outcome) "
        "VALUES ('t', ?, 'commit', 'ok')"
    )
    with db.transaction() as connection:
        connection.execute(insert, ("kept",))
    with pytest.raises(RuntimeError), db.transaction() as connection:
        connection.execute(insert, ("lost",))
        raise RuntimeError("boom")
    with db.connection() as connection:
        rows = [r[0] for r in connection.execute("SELECT project FROM events")]
    assert rows == ["kept"]


def test_constraint_violations_surface_as_storage_errors(db: Database) -> None:
    with pytest.raises(StorageError), db.transaction() as connection:
        connection.execute(
            "INSERT INTO events (created_at, project, kind, outcome) "
            "VALUES ('t', 'p', 'bogus-kind', 'ok')"
        )


def test_unopenable_path_is_a_storage_error(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(StorageError):
        Database(blocker / "history.db").initialize()


def test_concurrent_writers_do_not_lose_rows_or_error(db: Database) -> None:
    errors: list[BaseException] = []

    def write(worker: int) -> None:
        try:
            for i in range(25):
                with db.transaction() as connection:
                    connection.execute(
                        "INSERT INTO events (created_at, project, kind, outcome) "
                        "VALUES ('t', ?, 'commit', 'ok')",
                        (f"w{worker}-{i}",),
                    )
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors
    with db.connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 200


def test_readers_are_not_blocked_by_a_writer(db: Database) -> None:
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO events (created_at, project, kind, outcome) "
            "VALUES ('t', 'p', 'commit', 'ok')"
        )
        with db.connection() as reader:  # WAL: sees the last committed state
            assert reader.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_several_processes_can_initialize_the_same_file_at_once(tmp_path: Path) -> None:
    import gitgatekeeper

    path = tmp_path / "shared" / "history.db"
    code = (
        "import sys; from pathlib import Path; "
        "from gitgatekeeper.storage.database import Database; "
        "Database(Path(sys.argv[1])).initialize()"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(gitgatekeeper.__file__).parents[1])}
    procs = [
        subprocess.Popen([sys.executable, "-c", code, str(path)], env=env)
        for _ in range(5)
    ]
    assert [p.wait(60) for p in procs] == [0] * 5
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_a_failing_migration_leaves_the_schema_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "h.db"
    Database(path).initialize()
    current = database_module.SCHEMA_VERSION
    migrations = {
        **database_module._MIGRATIONS,
        current + 1: ("CREATE TABLE half_done (x)", "THIS IS NOT SQL"),
    }
    monkeypatch.setattr(database_module, "_MIGRATIONS", migrations)
    monkeypatch.setattr(database_module, "SCHEMA_VERSION", current + 1)
    with pytest.raises(StorageError):
        Database(path).initialize()
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == current
        names = {r[0] for r in connection.execute("SELECT name FROM sqlite_master")}
    assert "half_done" not in names


class _FlakyWal:
    """A connection whose WAL switch says 'locked' a few times first."""

    def __init__(self, failures: int, mode: str = "delete") -> None:
        self.failures = failures
        self.mode = mode
        self.calls = 0

    def execute(self, sql: str):  # type: ignore[no-untyped-def]
        import sqlite3

        class Cursor:
            def __init__(self, value: str | None) -> None:
                self.value = value

            def fetchone(self):  # type: ignore[no-untyped-def]
                return (self.value,) if self.value is not None else None

        if sql == "PRAGMA journal_mode":
            return Cursor(self.mode)
        self.calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise sqlite3.OperationalError("database is locked")
        self.mode = "wal"
        return Cursor("wal")


def test_wal_switch_is_retried_when_another_process_holds_the_lock(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "h.db", busy_timeout=5.0)
    connection = _FlakyWal(failures=3)
    db._enable_wal(connection)  # type: ignore[arg-type]
    assert connection.calls == 4 and connection.mode == "wal"


def test_wal_switch_is_skipped_when_already_wal(tmp_path: Path) -> None:
    connection = _FlakyWal(failures=99, mode="WAL")
    Database(tmp_path / "h.db")._enable_wal(connection)  # type: ignore[arg-type]
    assert connection.calls == 0


def test_wal_switch_gives_up_after_the_timeout(tmp_path: Path) -> None:
    import sqlite3

    connection = _FlakyWal(failures=10**6)
    with pytest.raises(sqlite3.OperationalError):
        Database(tmp_path / "h.db", busy_timeout=0.2)._enable_wal(connection)  # type: ignore[arg-type]
    assert connection.calls >= 2


def test_other_sqlite_errors_are_not_retried(tmp_path: Path) -> None:
    import sqlite3

    class Broken(_FlakyWal):
        def execute(self, sql: str):  # type: ignore[no-untyped-def]
            if sql == "PRAGMA journal_mode":
                return super().execute(sql)
            self.calls += 1
            raise sqlite3.OperationalError("disk I/O error")

    connection = Broken(failures=0)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        Database(tmp_path / "h.db")._enable_wal(connection)  # type: ignore[arg-type]
    assert connection.calls == 1
