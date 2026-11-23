"""Per-project inactivity tracking.

A pure state machine with an injectable clock, so every timing rule can be
tested without sleeping. It is **not** thread-safe: :class:`InactivityDetector`
guards it with a lock.

Each project is in one of three states::

    IDLE ──activity──▶ PENDING ──quiet for N seconds──▶ RUNNING ──finish──▶ IDLE
                          ▲  └─activity restarts the countdown       │
                          └──────── activity arrived while RUNNING ───┘

``RUNNING`` is what prevents two analyses from overlapping in one repository:
a running project is never handed out again until :meth:`finish` is called.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from gitgatekeeper.config import AppConfig


class ProjectState(StrEnum):
    IDLE = "idle"  # nothing pending
    PENDING = "pending"  # changes seen, waiting for the quiet period
    RUNNING = "running"  # eligible work is in progress


@dataclass(frozen=True, slots=True)
class InactivitySnapshot:
    """Read-only view of one project, for status displays."""

    project: str
    state: ProjectState
    threshold_seconds: float
    idle_seconds: float | None  # since the last relevant change; None when IDLE
    remaining_seconds: float | None  # until eligible; only while PENDING


@dataclass(slots=True)
class _Entry:
    threshold: float
    state: ProjectState = ProjectState.IDLE
    last_activity: float = 0.0
    activity_during_run: bool = False

    @property
    def due_at(self) -> float:
        return self.last_activity + self.threshold


def thresholds_from_config(config: AppConfig) -> dict[str, float]:
    """Inactivity window in seconds for every *enabled* project.

    Per-project overrides win over the global value.
    """
    return {
        project.name: config.effective_inactivity_minutes(project) * 60.0
        for project in config.projects
        if project.enabled
    }


class InactivityTracker:
    def __init__(
        self,
        thresholds: Mapping[str, float],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        for name, seconds in thresholds.items():
            if seconds <= 0:
                raise ValueError(f"threshold for {name!r} must be positive")
        self._clock = clock
        self._entries = {name: _Entry(seconds) for name, seconds in thresholds.items()}

    def record_activity(self, project: str, age: float = 0.0) -> None:
        """Register a relevant change in ``project``.

        ``age`` is how many seconds ago the change really happened (events are
        delivered after a debounce delay); the clock never moves backwards.
        """
        entry = self._entry(project)
        at = self._clock() - max(age, 0.0)
        if entry.state is ProjectState.IDLE:
            entry.state = ProjectState.PENDING
            entry.last_activity = at
            return
        entry.last_activity = max(entry.last_activity, at)
        if entry.state is ProjectState.RUNNING:
            entry.activity_during_run = True

    def take_eligible(self) -> list[str]:
        """Move every project whose quiet period elapsed to RUNNING and return it."""
        now = self._clock()
        eligible = [
            name
            for name, entry in self._entries.items()
            if entry.state is ProjectState.PENDING and entry.due_at <= now
        ]
        for name in eligible:
            entry = self._entries[name]
            entry.state = ProjectState.RUNNING
            entry.activity_during_run = False
        return eligible

    def finish(self, project: str) -> None:
        """Mark the run of ``project`` as over.

        If the project changed again meanwhile it goes back to PENDING (its
        countdown keeps running from that newer change); otherwise to IDLE.
        """
        entry = self._entry(project)
        if entry.state is not ProjectState.RUNNING:
            raise RuntimeError(f"project {project!r} is not running")
        entry.state = (
            ProjectState.PENDING if entry.activity_during_run else ProjectState.IDLE
        )
        entry.activity_during_run = False

    def next_due_in(self) -> float | None:
        """Seconds until the earliest PENDING project is eligible (``<= 0`` if due)."""
        due = [
            entry.due_at
            for entry in self._entries.values()
            if entry.state is ProjectState.PENDING
        ]
        return min(due) - self._clock() if due else None

    def snapshot(self) -> list[InactivitySnapshot]:
        now = self._clock()
        result: list[InactivitySnapshot] = []
        for name, entry in self._entries.items():
            idle = (
                None if entry.state is ProjectState.IDLE else now - entry.last_activity
            )
            remaining = (
                max(entry.due_at - now, 0.0)
                if entry.state is ProjectState.PENDING
                else None
            )
            result.append(
                InactivitySnapshot(name, entry.state, entry.threshold, idle, remaining)
            )
        return result

    def _entry(self, project: str) -> _Entry:
        try:
            return self._entries[project]
        except KeyError:
            raise KeyError(f"unknown project: {project!r}") from None
