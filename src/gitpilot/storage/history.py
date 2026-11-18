"""History of what GitPilot did, kept in SQLite.

Stores commit metadata (message, branch, file *names*) and one event per cycle,
including skipped and failed ones. It never stores file contents or diffs.
All queries are parameterised.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from pathlib import Path

from gitpilot.storage.database import Database, StorageError
from gitpilot.storage.models import CommitRecord, EventRecord

DEFAULT_EVENT_LIMIT = 50
DEFAULT_COMMIT_LIMIT = 20
MAX_DETAIL_LENGTH = 1000

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _stamp(clock: Clock) -> str:
    return clock().astimezone(UTC).isoformat(timespec="seconds")


class HistoryStore:
    def __init__(self, database: Database, *, clock: Clock = _utc_now) -> None:
        self._db = database
        self._clock = clock

    @classmethod
    def open(cls, path: Path, *, clock: Clock = _utc_now) -> HistoryStore:
        """Open (creating if needed) the history database at ``path``."""
        database = Database(path)
        database.initialize()
        return cls(database, clock=clock)

    # -- writing --
    def add_commit(
        self,
        *,
        project: str,
        repo: Path | str,
        oid: str,
        branch: str | None,
        type: str,
        scope: str | None,
        subject: str,
        body: str,
        confidence: str,
        files: Collection[str],
        fingerprint: str,
    ) -> bool:
        """Record a commit. Returns False if this commit or change set is known."""
        with self._db.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO commits
                    (created_at, project, repo, oid, branch, type, scope, subject,
                     body, confidence, files, fingerprint)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _stamp(self._clock),
                    project,
                    str(repo),
                    oid,
                    branch,
                    type,
                    scope,
                    subject,
                    body,
                    confidence,
                    json.dumps(sorted(files), ensure_ascii=False),
                    fingerprint,
                ),
            )
            return cursor.rowcount == 1

    def add_event(
        self,
        *,
        project: str,
        kind: str,
        outcome: str,
        reason: str | None = None,
        detail: str = "",
        commit_oid: str | None = None,
    ) -> int:
        if len(detail) > MAX_DETAIL_LENGTH:
            detail = detail[: MAX_DETAIL_LENGTH - 3] + "..."
        with self._db.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO events
                    (created_at, project, kind, outcome, reason, detail, commit_oid)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _stamp(self._clock),
                    project,
                    kind,
                    outcome,
                    reason,
                    detail,
                    commit_oid,
                ),
            )
            return int(cursor.lastrowid or 0)

    def mark_pushed(
        self, repo: Path | str, oids: Collection[str], *, remote: str, ref: str
    ) -> int:
        """Mark recorded commits as published; returns how many were updated."""
        updated = 0
        stamp = _stamp(self._clock)
        with self._db.transaction() as connection:
            for oid in oids:
                cursor = connection.execute(
                    """
                    UPDATE commits SET pushed_at = ?, push_remote = ?, push_ref = ?
                    WHERE repo = ? AND oid = ? AND pushed_at IS NULL
                    """,
                    (stamp, remote, ref, str(repo), oid),
                )
                updated += cursor.rowcount
        return updated

    def prune_events(self, keep: int) -> int:
        """Delete all but the newest ``keep`` events. Commits are never pruned."""
        if keep < 0:
            raise ValueError("keep must not be negative")
        with self._db.transaction() as connection:
            cursor = connection.execute(
                """
                DELETE FROM events WHERE id NOT IN
                    (SELECT id FROM events ORDER BY id DESC LIMIT ?)
                """,
                (keep,),
            )
            return cursor.rowcount

    # -- lookups used by the engines --
    def owns_commit(self, oid: str) -> bool:
        """True if GitPilot recorded creating commit ``oid``."""
        with self._db.connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM commits WHERE oid = ? LIMIT 1", (oid,)
            ).fetchone()
        return row is not None

    def has_fingerprint(self, fingerprint: str) -> bool:
        """True if a change set with this fingerprint was already committed."""
        with self._db.connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM commits WHERE fingerprint = ? LIMIT 1", (fingerprint,)
            ).fetchone()
        return row is not None

    # -- queries for the CLI --
    def recent_commits(
        self, project: str | None = None, limit: int = DEFAULT_COMMIT_LIMIT
    ) -> list[CommitRecord]:
        sql = "SELECT * FROM commits"
        params: list[object] = []
        if project is not None:
            sql += " WHERE project = ?"
            params.append(project)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(_limit(limit))
        with self._db.connection() as connection:
            return [_commit(row) for row in connection.execute(sql, params)]

    def unpushed_commits(self, repo: Path | str) -> list[CommitRecord]:
        with self._db.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM commits WHERE repo = ? AND pushed_at IS NULL "
                "ORDER BY id DESC",
                (str(repo),),
            )
            return [_commit(row) for row in rows]

    def recent_events(
        self,
        project: str | None = None,
        *,
        kind: str | None = None,
        limit: int = DEFAULT_EVENT_LIMIT,
    ) -> list[EventRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if project is not None:
            clauses.append("project = ?")
            params.append(project)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(_limit(limit))
        with self._db.connection() as connection:
            rows = connection.execute(
                f"SELECT * FROM events{where} ORDER BY id DESC LIMIT ?", params
            )
            return [_event(row) for row in rows]

    def has_commit_since(self, project: str, since: datetime) -> bool:
        """True if GitPilot recorded a commit for ``project`` at or after ``since``."""
        with self._db.connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM commits WHERE project = ? AND created_at >= ? LIMIT 1",
                (project, _stamp(lambda: since)),
            ).fetchone()
        return row is not None

    def last_commit(self, project: str) -> CommitRecord | None:
        found = self.recent_commits(project, 1)
        return found[0] if found else None

    def last_event(self, project: str, kind: str | None = None) -> EventRecord | None:
        found = self.recent_events(project, kind=kind, limit=1)
        return found[0] if found else None


def _limit(value: int) -> int:
    if value < 1:
        raise ValueError("limit must be at least 1")
    return value


def _commit(row: sqlite3.Row) -> CommitRecord:
    try:
        files = tuple(json.loads(row["files"]))
    except (TypeError, ValueError) as exc:
        raise StorageError(f"commit {row['id']} has unreadable file list") from exc
    return CommitRecord(
        id=row["id"],
        created_at=row["created_at"],
        project=row["project"],
        repo=row["repo"],
        oid=row["oid"],
        branch=row["branch"],
        type=row["type"],
        scope=row["scope"],
        subject=row["subject"],
        body=row["body"],
        confidence=row["confidence"],
        files=files,
        fingerprint=row["fingerprint"],
        pushed_at=row["pushed_at"],
        push_remote=row["push_remote"],
        push_ref=row["push_ref"],
    )


def _event(row: sqlite3.Row) -> EventRecord:
    return EventRecord(
        id=row["id"],
        created_at=row["created_at"],
        project=row["project"],
        kind=row["kind"],
        outcome=row["outcome"],
        reason=row["reason"],
        detail=row["detail"],
        commit_oid=row["commit_oid"],
    )
