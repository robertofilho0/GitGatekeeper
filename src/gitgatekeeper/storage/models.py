"""Records read back from the history database."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CommitRecord:
    id: int
    created_at: str  # UTC, ISO 8601
    project: str
    repo: str
    oid: str
    branch: str | None
    type: str
    scope: str | None
    subject: str
    body: str
    confidence: str
    files: tuple[str, ...]
    fingerprint: str
    pushed_at: str | None = None
    push_remote: str | None = None
    push_ref: str | None = None
    undone_at: str | None = None

    @property
    def header(self) -> str:
        scope = f"({self.scope})" if self.scope else ""
        return f"{self.type}{scope}: {self.subject}"

    @property
    def pushed(self) -> bool:
        return self.pushed_at is not None

    @property
    def undone(self) -> bool:
        return self.undone_at is not None


@dataclass(frozen=True, slots=True)
class EventRecord:
    id: int
    created_at: str
    project: str
    kind: str  # "commit" or "push"
    outcome: str
    reason: str | None
    detail: str
    commit_oid: str | None


@dataclass(frozen=True, slots=True)
class PendingRecord:
    """A commit GitGatekeeper prepared and is holding for the user's decision."""

    id: int
    created_at: str
    project: str
    repo: str
    branch: str | None
    type: str
    scope: str | None
    subject: str
    body: str
    confidence: str
    files: tuple[str, ...]
    content_digest: str
    status: str  # pending, approved, rejected or stale
    decided_at: str | None = None
    note: str = ""
    commit_oid: str | None = None

    @property
    def header(self) -> str:
        scope = f"({self.scope})" if self.scope else ""
        return f"{self.type}{scope}: {self.subject}"
