"""Event types emitted by the repository monitor."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from gitgatekeeper.core.filters import is_ignored_file


class ChangeKind(StrEnum):
    CREATED = "created"
    MODIFIED = "modified"
    DELETED = "deleted"
    MOVED = "moved"


@dataclass(frozen=True, slots=True)
class FileChange:
    """A single file change. Paths are relative to the repository root."""

    kind: ChangeKind
    path: Path
    dest_path: Path | None = None  # only for MOVED


@dataclass(frozen=True, slots=True)
class ProjectActivity:
    """A debounced batch of relevant changes in one project."""

    project: str
    repo: Path
    changes: tuple[FileChange, ...]
    occurred_at: datetime  # timezone-aware UTC time of the last raw event


def drop_ignored(
    changes: tuple[FileChange, ...], ignored: set[str]
) -> tuple[FileChange, ...]:
    """Apply a set of ``.gitignore``-ignored POSIX paths to ``changes``.

    Mirrors the move rules of :func:`translate_file_event`: a move out of an
    ignored path is a creation, a move into one is a deletion.
    """
    kept: list[FileChange] = []
    for change in changes:
        src_ignored = change.path.as_posix() in ignored
        if change.kind is not ChangeKind.MOVED:
            if not src_ignored:
                kept.append(change)
            continue
        assert change.dest_path is not None
        dest_ignored = change.dest_path.as_posix() in ignored
        if src_ignored and dest_ignored:
            continue
        if src_ignored:
            kept.append(FileChange(ChangeKind.MODIFIED, change.dest_path))
        elif dest_ignored:
            kept.append(FileChange(ChangeKind.DELETED, change.path))
        else:
            kept.append(change)
    return tuple(kept)


def translate_file_event(
    kind: ChangeKind, src: Path, dest: Path | None = None
) -> FileChange | None:
    """Build a :class:`FileChange`, or ``None`` if the event is irrelevant.

    Moves are normalised against the static filters: renaming a temporary file
    onto a real one (an editor's atomic save) is a modification of the real
    file, and renaming a real file to a temporary name is a deletion.
    """
    if kind is not ChangeKind.MOVED:
        return None if is_ignored_file(src) else FileChange(kind, src)

    if dest is None:
        raise ValueError("a MOVED change requires a destination")
    src_ignored = is_ignored_file(src)
    dest_ignored = is_ignored_file(dest)
    if src_ignored and dest_ignored:
        return None
    if src_ignored:
        return FileChange(ChangeKind.MODIFIED, dest)
    if dest_ignored:
        return FileChange(ChangeKind.DELETED, src)
    return FileChange(ChangeKind.MOVED, src, dest)
