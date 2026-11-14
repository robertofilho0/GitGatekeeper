"""Immutable data model describing the state of a Git repository."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class ChangeType(StrEnum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    RENAMED = "renamed"
    COPIED = "copied"
    TYPE_CHANGED = "type-changed"


class Operation(StrEnum):
    """A multi-step Git operation that is currently in progress."""

    MERGE = "merge"
    REBASE = "rebase"
    CHERRY_PICK = "cherry-pick"
    REVERT = "revert"
    BISECT = "bisect"
    APPLY_MAILBOX = "am"


@dataclass(frozen=True, slots=True)
class FileStatus:
    """Status of one path.

    ``staged`` is the change recorded in the index (what a commit would
    contain); ``unstaged`` is the further change in the working tree. A file
    can have both. Untracked and conflicted files carry neither.
    """

    path: str
    staged: ChangeType | None = None
    unstaged: ChangeType | None = None
    orig_path: str | None = None  # source path of a rename or copy
    untracked: bool = False
    conflicted: bool = False
    submodule: bool = False

    @property
    def changes(self) -> frozenset[ChangeType]:
        return frozenset(c for c in (self.staged, self.unstaged) if c is not None)


@dataclass(frozen=True, slots=True)
class BranchInfo:
    name: str | None  # None when HEAD is detached
    oid: str | None  # None when the branch has no commits yet
    detached: bool = False
    unborn: bool = False
    upstream: str | None = None
    ahead: int | None = None  # None when there is no (valid) upstream
    behind: int | None = None


@dataclass(frozen=True, slots=True)
class RepositorySnapshot:
    """Point-in-time state of a repository, as reported by Git.

    A snapshot goes stale the moment the user touches the repository, so
    anything that acts on it must verify the state again right before acting.
    """

    root: Path
    branch: BranchInfo
    files: tuple[FileStatus, ...]
    operations: tuple[Operation, ...] = ()
    index_locked: bool = False

    @property
    def staged(self) -> tuple[FileStatus, ...]:
        """Files with changes already in the index."""
        return tuple(f for f in self.files if f.staged is not None)

    @property
    def unstaged(self) -> tuple[FileStatus, ...]:
        """Tracked files with working-tree changes not yet in the index."""
        return tuple(f for f in self.files if f.unstaged is not None)

    @property
    def untracked(self) -> tuple[FileStatus, ...]:
        return tuple(f for f in self.files if f.untracked)

    @property
    def conflicted(self) -> tuple[FileStatus, ...]:
        return tuple(f for f in self.files if f.conflicted)

    @property
    def is_clean(self) -> bool:
        return not self.files

    def files_with(self, change: ChangeType) -> tuple[FileStatus, ...]:
        """Files whose staged or unstaged change is ``change``."""
        return tuple(f for f in self.files if change in f.changes)

    @property
    def blockers(self) -> tuple[str, ...]:
        """Reasons why automatic commits should not run on this repository.

        Empty when nothing stands in the way. This describes the state only;
        deciding what to do about it belongs to the commit engine.
        """
        reasons: list[str] = []
        reasons.extend(f"{op.value} in progress" for op in self.operations)
        if self.index_locked:
            reasons.append("index is locked by another Git process")
        if self.conflicted:
            reasons.append("unresolved merge conflicts")
        if self.branch.detached:
            reasons.append("HEAD is detached")
        return tuple(reasons)
