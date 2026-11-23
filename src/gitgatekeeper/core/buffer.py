"""Per-project debouncing and coalescing of file changes.

The buffer is a pure data structure with injectable clocks so it can be tested
without sleeping. It is **not** thread-safe: the monitor guards it with a lock.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from gitgatekeeper.core.events import ChangeKind, FileChange


def merge_changes(old: FileChange, new: FileChange) -> FileChange | None:
    """Combine two successive changes to the same path.

    Returns ``None`` when they cancel out (a file created and deleted inside
    one debounce window never existed as far as Git is concerned).
    """
    pair = (old.kind, new.kind)
    if pair == (ChangeKind.CREATED, ChangeKind.DELETED):
        return None
    if old.kind is ChangeKind.CREATED and new.kind is ChangeKind.MODIFIED:
        return old
    if pair == (ChangeKind.DELETED, ChangeKind.CREATED):
        return FileChange(ChangeKind.MODIFIED, new.path)
    if pair == (ChangeKind.MODIFIED, ChangeKind.CREATED):
        return old
    return new


@dataclass(frozen=True, slots=True)
class PendingBatch:
    project: str
    changes: tuple[FileChange, ...]
    last_event_wall: float  # epoch seconds of the most recent raw event


@dataclass(slots=True)
class _Pending:
    changes: dict[Path, FileChange]
    first_seen: float
    last_seen: float
    last_wall: float


class ChangeBuffer:
    """Collects changes per project and releases them once things go quiet.

    A project's batch is due ``debounce`` seconds after its last event, but no
    later than ``max_wait`` seconds after its first, so a continuous stream of
    events cannot postpone delivery forever.
    """

    def __init__(
        self,
        debounce: float,
        max_wait: float,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if debounce <= 0 or max_wait < debounce:
            raise ValueError("require 0 < debounce <= max_wait")
        self._debounce = debounce
        self._max_wait = max_wait
        self._clock = clock
        self._wall_clock = wall_clock
        self._pending: dict[str, _Pending] = {}

    def __len__(self) -> int:
        return len(self._pending)

    def add(self, project: str, change: FileChange) -> None:
        now = self._clock()
        wall = self._wall_clock()
        entry = self._pending.get(project)
        if entry is None:
            entry = _Pending({}, first_seen=now, last_seen=now, last_wall=wall)
            self._pending[project] = entry
        else:
            entry.last_seen = now
            entry.last_wall = wall

        existing = entry.changes.get(change.path)
        merged = change if existing is None else merge_changes(existing, change)
        if merged is None:
            del entry.changes[change.path]
            if not entry.changes:
                del self._pending[project]
        else:
            entry.changes[change.path] = merged

    def discard(self, project: str) -> None:
        self._pending.pop(project, None)

    def next_due_in(self) -> float | None:
        """Seconds until the earliest batch is due (``<= 0`` if overdue)."""
        if not self._pending:
            return None
        now = self._clock()
        return min(self._due_at(entry) for entry in self._pending.values()) - now

    def pop_due(self) -> list[PendingBatch]:
        now = self._clock()
        due = [
            name for name, entry in self._pending.items() if self._due_at(entry) <= now
        ]
        return [self._pop(name) for name in due]

    def pop_all(self) -> list[PendingBatch]:
        return [self._pop(name) for name in list(self._pending)]

    def _due_at(self, entry: _Pending) -> float:
        return min(entry.last_seen + self._debounce, entry.first_seen + self._max_wait)

    def _pop(self, project: str) -> PendingBatch:
        entry = self._pending.pop(project)
        return PendingBatch(
            project=project,
            changes=tuple(entry.changes.values()),
            last_event_wall=entry.last_wall,
        )
