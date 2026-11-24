"""SQLite access: private file, versioned schema, short-lived connections.

Every operation opens its own connection, so the database is safe to use from
the detector's worker threads and from the CLI at the same time as the running
service (WAL mode, a busy timeout, ``BEGIN IMMEDIATE`` for writes).

Nothing here deletes or repairs a damaged database: it reports the problem and
leaves the file for the user to inspect.
"""

from __future__ import annotations

import contextlib
import os
import random
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path

SCHEMA_VERSION = 3
BUSY_TIMEOUT_SECONDS = 5.0

_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """
        CREATE TABLE commits (
            id          INTEGER PRIMARY KEY,
            created_at  TEXT NOT NULL,
            project     TEXT NOT NULL,
            repo        TEXT NOT NULL,
            oid         TEXT NOT NULL,
            branch      TEXT,
            type        TEXT NOT NULL,
            scope       TEXT,
            subject     TEXT NOT NULL,
            body        TEXT NOT NULL DEFAULT '',
            confidence  TEXT NOT NULL,
            files       TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            pushed_at   TEXT,
            push_remote TEXT,
            push_ref    TEXT,
            UNIQUE (repo, oid),
            UNIQUE (repo, fingerprint)
        )
        """,
        "CREATE INDEX commits_project ON commits (project, id DESC)",
        "CREATE INDEX commits_oid ON commits (oid)",
        "CREATE INDEX commits_fingerprint ON commits (fingerprint)",
        """
        CREATE TABLE events (
            id         INTEGER PRIMARY KEY,
            created_at TEXT NOT NULL,
            project    TEXT NOT NULL,
            kind       TEXT NOT NULL CHECK (kind IN ('commit', 'push')),
            outcome    TEXT NOT NULL,
            reason     TEXT,
            detail     TEXT NOT NULL DEFAULT '',
            commit_oid TEXT
        )
        """,
        "CREATE INDEX events_project ON events (project, id DESC)",
    ),
    2: (
        # Commits GitGatekeeper prepared and is holding until the user decides.
        """
        CREATE TABLE pending (
            id             INTEGER PRIMARY KEY,
            created_at     TEXT NOT NULL,
            decided_at     TEXT,
            project        TEXT NOT NULL,
            repo           TEXT NOT NULL,
            branch         TEXT,
            type           TEXT NOT NULL,
            scope          TEXT,
            subject        TEXT NOT NULL,
            body           TEXT NOT NULL DEFAULT '',
            confidence     TEXT NOT NULL,
            files          TEXT NOT NULL,
            content_digest TEXT NOT NULL,
            status         TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected', 'stale')),
            note           TEXT NOT NULL DEFAULT '',
            commit_oid     TEXT,
            UNIQUE (repo, content_digest)
        )
        """,
        "CREATE INDEX pending_status ON pending (status, id)",
    ),
    3: (
        # A commit the user took back with `gitgatekeeper undo`.
        "ALTER TABLE commits ADD COLUMN undone_at TEXT",
    ),
}


class StorageError(Exception):
    """The history database cannot be opened, read or written."""


class Database:
    def __init__(
        self, path: Path, *, busy_timeout: float = BUSY_TIMEOUT_SECONDS
    ) -> None:
        self._path = path
        self._busy_timeout = busy_timeout

    @property
    def path(self) -> Path:
        return self._path

    def initialize(self) -> None:
        """Create the private file if needed and bring the schema up to date."""
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
            os.close(fd)
        except OSError as exc:
            raise StorageError(f"cannot create {self._path}: {exc}") from exc

        with self._connect() as connection:
            self._check_integrity(connection)
            self._enable_wal(connection)
            self._migrate(connection)

    @contextlib.contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """A connection for reading (autocommit)."""
        with self._connect() as connection:
            yield connection

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """A connection inside one write transaction (committed on success)."""
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise StorageError(f"cannot start a transaction: {exc}") from exc
            try:
                yield connection
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    connection.execute("ROLLBACK")
                raise
            try:
                connection.execute("COMMIT")
            except sqlite3.Error as exc:
                with contextlib.suppress(sqlite3.Error):
                    connection.execute("ROLLBACK")
                raise StorageError(f"cannot commit: {exc}") from exc

    # -- internals --
    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        try:
            connection = sqlite3.connect(
                self._path,
                timeout=self._busy_timeout,
                isolation_level=None,  # explicit transactions only
            )
        except sqlite3.Error as exc:
            raise StorageError(f"cannot open {self._path}: {exc}") from exc
        try:
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA foreign_keys = ON")
            except sqlite3.Error as exc:
                raise StorageError(f"cannot use {self._path}: {exc}") from exc
            yield connection
        except sqlite3.Error as exc:
            raise StorageError(f"database error in {self._path}: {exc}") from exc
        finally:
            connection.close()

    def _enable_wal(self, connection: sqlite3.Connection) -> None:
        """Switch to WAL, tolerating other processes doing the same right now.

        SQLite may answer "database is locked" to this particular PRAGMA at once,
        without waiting for the busy timeout, when another connection is
        switching modes (several processes opening a new file together). It is
        harmless to try again, and a no-op once somebody else has finished.
        """
        deadline = time.monotonic() + self._busy_timeout
        while True:
            try:
                row = connection.execute("PRAGMA journal_mode").fetchone()
                if row is not None and str(row[0]).lower() == "wal":
                    return
                connection.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                text = str(exc).lower()
                busy = "locked" in text or "busy" in text
                if not busy or time.monotonic() >= deadline:
                    raise
                time.sleep(random.uniform(0.01, 0.05))

    def _check_integrity(self, connection: sqlite3.Connection) -> None:
        try:
            result = connection.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError as exc:
            raise StorageError(
                f"{self._path} is not a valid database ({exc}); "
                "move it aside to start a fresh history"
            ) from exc
        if result is None or result[0] != "ok":
            raise StorageError(
                f"{self._path} is damaged ({result[0] if result else 'no result'}); "
                "move it aside to start a fresh history"
            )

    def _migrate(self, connection: sqlite3.Connection) -> None:
        current = connection.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA_VERSION:
            raise StorageError(
                f"{self._path} was written by a newer GitGatekeeper "
                f"(schema {current}, this version understands {SCHEMA_VERSION})"
            )
        if current == SCHEMA_VERSION:
            return
        connection.execute("BEGIN IMMEDIATE")
        try:
            # Re-read inside the lock: another process may have migrated already.
            current = connection.execute("PRAGMA user_version").fetchone()[0]
            for version in range(current + 1, SCHEMA_VERSION + 1):
                for statement in _MIGRATIONS[version]:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {int(version)}")
            connection.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")
            raise
