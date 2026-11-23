"""Multi-repository file monitor built on Watchdog.

Design notes
------------
* Each repository gets one non-recursive watch on its root plus one recursive
  watch per *top-level* directory. Directories such as ``node_modules`` or
  ``.venv`` (and top-level directories ignored by ``.gitignore``) are never
  watched, which keeps inotify usage low.
* Raw events pass through cheap in-process filters, then are coalesced per
  project by a :class:`ChangeBuffer` (debounce). ``.gitignore`` is applied once
  per delivered batch via ``git check-ignore``, not once per event.
* Only the root watch decides when top-level directories appear or vanish:
  it sees them in order, from a single kernel queue. The recursive watches
  also emit a "deleted" event for their own directory, which can arrive after
  the directory was recreated and would wrongly drop the new watch.
* Dropping a watch discards the events still queued for it, so when a
  top-level directory disappears its removal is reported as one ``DELETED``
  change of the directory itself. That signal comes from the root watch and
  never depends on file events that may have been lost.
* Observer threads only enqueue; a single worker thread attaches new
  directories and delivers batches, so a slow callback cannot stall event
  collection and one project can never block another.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from watchdog.events import (
    DirCreatedEvent,
    DirDeletedEvent,
    DirMovedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver, ObservedWatch

from gitgatekeeper.core.buffer import ChangeBuffer, PendingBatch
from gitgatekeeper.core.events import (
    ChangeKind,
    FileChange,
    ProjectActivity,
    drop_ignored,
    translate_file_event,
)
from gitgatekeeper.core.filters import is_ignored_dir_name
from gitgatekeeper.git import GitError, find_ignored

logger = logging.getLogger(__name__)

ActivityCallback = Callable[[ProjectActivity], None]

DEFAULT_DEBOUNCE_SECONDS = 2.0
DEFAULT_MAX_WAIT_SECONDS = 10.0
STOP_JOIN_TIMEOUT_SECONDS = 5.0

_WATCHED_EVENTS = [
    FileCreatedEvent,
    FileModifiedEvent,
    FileDeletedEvent,
    FileMovedEvent,
    DirCreatedEvent,
    DirDeletedEvent,
    DirMovedEvent,
]
_KINDS = {
    "created": ChangeKind.CREATED,
    "modified": ChangeKind.MODIFIED,
    "deleted": ChangeKind.DELETED,
    "moved": ChangeKind.MOVED,
}

_Action = Literal["attach", "detach"]


@dataclass(frozen=True, slots=True)
class MonitoredProject:
    name: str
    repo: Path  # absolute repository root


class _Handler(FileSystemEventHandler):
    def __init__(self, callback: Callable[[FileSystemEvent], None]) -> None:
        super().__init__()
        self._callback = callback

    def on_any_event(self, event: FileSystemEvent) -> None:
        self._callback(event)


@dataclass(slots=True)
class _ProjectState:
    project: MonitoredProject
    handler: _Handler
    root_watch: ObservedWatch | None = None
    dir_watches: dict[str, ObservedWatch] = field(default_factory=dict)


class RepositoryMonitor:
    """Watches several repositories and reports debounced, filtered activity.

    ``on_activity`` runs on the monitor's worker thread. An exception raised by
    it is logged with its traceback and does not stop the monitor.
    """

    def __init__(
        self,
        projects: Sequence[MonitoredProject],
        on_activity: ActivityCallback,
        *,
        debounce: float = DEFAULT_DEBOUNCE_SECONDS,
        max_wait: float = DEFAULT_MAX_WAIT_SECONDS,
    ) -> None:
        names = [p.name for p in projects]
        if len(set(names)) != len(names):
            raise ValueError("project names must be unique")
        self._projects = {p.name: p for p in projects}
        self._on_activity = on_activity
        self._debounce = debounce
        self._max_wait = max_wait

        self._lifecycle_lock = threading.Lock()
        self._cond = threading.Condition()
        self._buffer = ChangeBuffer(debounce, max_wait)  # validates the arguments
        self._requests: list[tuple[_Action, str, Path]] = []
        self._stopping = False
        self._observer: BaseObserver | None = None
        self._worker: threading.Thread | None = None
        self._states: dict[str, _ProjectState] = {}
        self._errors: dict[str, str] = {}

    # -- public API ------------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self._observer is not None

    @property
    def watched_projects(self) -> list[str]:
        """Names of projects that are actually being watched."""
        return [name for name in self._projects if name in self._states]

    @property
    def errors(self) -> dict[str, str]:
        """Projects that could not be watched, with the reason."""
        return dict(self._errors)

    def start(self) -> None:
        """Begin watching. May be called again after :meth:`stop`."""
        with self._lifecycle_lock:
            if self._observer is not None:
                raise RuntimeError("monitor is already running")
            self._buffer = ChangeBuffer(self._debounce, self._max_wait)
            self._requests = []
            self._stopping = False
            self._states = {}
            self._errors = {}

            observer = Observer()
            for project in self._projects.values():
                self._start_project(observer, project)
            observer.start()
            worker = threading.Thread(
                target=self._run, name="gitgatekeeper-monitor", daemon=True
            )
            worker.start()
            self._observer = observer
            self._worker = worker

    def stop(self) -> None:
        """Stop watching and deliver any still-pending activity. Idempotent."""
        with self._lifecycle_lock:
            observer, worker = self._observer, self._worker
            if observer is None or worker is None:
                return
            observer.stop()
            observer.join(timeout=STOP_JOIN_TIMEOUT_SECONDS)
            with self._cond:
                self._stopping = True
                self._cond.notify_all()
            worker.join(timeout=STOP_JOIN_TIMEOUT_SECONDS)
            self._observer = None
            self._worker = None

    def __enter__(self) -> RepositoryMonitor:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # -- watch setup -----------------------------------------------------
    def _start_project(self, observer: BaseObserver, project: MonitoredProject) -> None:
        handler = _Handler(
            lambda event, p=project: self._handle_event(p, event, from_root=False)
        )
        root_handler = _Handler(
            lambda event, p=project: self._handle_event(p, event, from_root=True)
        )
        state = _ProjectState(project, handler)
        try:
            if not project.repo.is_dir():
                raise FileNotFoundError(f"directory not found: {project.repo}")
            state.root_watch = observer.schedule(
                root_handler,
                str(project.repo),
                recursive=False,
                event_filter=_WATCHED_EVENTS,
            )
            names = sorted(
                entry.name
                for entry in os.scandir(project.repo)
                if entry.is_dir(follow_symlinks=False)
                and not is_ignored_dir_name(entry.name)
            )
            ignored = self._ignored(project.repo, [f"{n}/" for n in names])
            for name in names:
                if f"{name}/" in ignored:
                    continue
                state.dir_watches[name] = observer.schedule(
                    handler,
                    str(project.repo / name),
                    recursive=True,
                    event_filter=_WATCHED_EVENTS,
                )
        except OSError as exc:
            for watch in (state.root_watch, *state.dir_watches.values()):
                if watch is not None:
                    observer.unschedule(watch)
            self._errors[project.name] = str(exc)
            logger.error("cannot watch %s: %s", project.name, exc)
            return
        self._states[project.name] = state

    @staticmethod
    def _ignored(repo: Path, paths: list[str]) -> set[str]:
        try:
            return find_ignored(repo, paths)
        except GitError as exc:
            # Fail open: watching a little too much is safe, missing work is not.
            logger.warning("cannot evaluate .gitignore in %s: %s", repo, exc)
            return set()

    # -- observer thread -------------------------------------------------
    def _handle_event(
        self, project: MonitoredProject, event: FileSystemEvent, *, from_root: bool
    ) -> None:
        kind = _KINDS.get(event.event_type)
        if kind is None:
            return
        src = self._relative(project, event.src_path)
        dest = None
        if kind is ChangeKind.MOVED:
            dest = self._relative(project, getattr(event, "dest_path", ""))

        if event.is_directory:
            if from_root:
                self._handle_directory(project, kind, src, dest)
            return
        if src is None and dest is None:
            return
        if kind is ChangeKind.MOVED:
            if src is None and dest is not None:  # moved in from outside
                change = translate_file_event(ChangeKind.CREATED, dest)
            elif dest is None and src is not None:  # moved out of the repo
                change = translate_file_event(ChangeKind.DELETED, src)
            elif src is not None and dest is not None:
                change = translate_file_event(ChangeKind.MOVED, src, dest)
            else:
                return
        elif src is not None:
            change = translate_file_event(kind, src)
        else:
            return
        if change is not None:
            with self._cond:
                self._buffer.add(project.name, change)
                self._cond.notify()

    def _handle_directory(
        self,
        project: MonitoredProject,
        kind: ChangeKind,
        src: Path | None,
        dest: Path | None,
    ) -> None:
        requests: list[tuple[_Action, str, Path]] = []
        if kind is ChangeKind.CREATED and src and len(src.parts) == 1:
            requests.append(("attach", project.name, src))
        elif kind is ChangeKind.DELETED and src and len(src.parts) == 1:
            requests.append(("detach", project.name, src))
        elif kind is ChangeKind.MOVED:
            if src and len(src.parts) == 1:
                requests.append(("detach", project.name, src))
            if dest and len(dest.parts) == 1:
                requests.append(("attach", project.name, dest))
        if requests:
            with self._cond:
                self._requests.extend(requests)
                self._cond.notify()

    @staticmethod
    def _relative(project: MonitoredProject, raw: str | bytes) -> Path | None:
        if not raw:
            return None
        try:
            relative = Path(os.fsdecode(raw)).relative_to(project.repo)
        except ValueError:
            return None
        return relative if relative.parts else None

    # -- worker thread ---------------------------------------------------
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stopping and not self._requests:
                    due = self._buffer.next_due_in()
                    if due is not None and due <= 0:
                        break
                    self._cond.wait(timeout=due)
                stopping = self._stopping
                requests, self._requests = self._requests, []
                batches = self._buffer.pop_all() if stopping else self._buffer.pop_due()
            if not stopping:
                for request in requests:
                    self._apply_request(*request)
            for batch in batches:
                self._deliver(batch)
            if stopping:
                return

    def _apply_request(self, action: _Action, name: str, relative: Path) -> None:
        state = self._states.get(name)
        observer = self._observer
        if state is None or observer is None:
            return
        top = relative.parts[0]
        if action == "detach":
            watch = state.dir_watches.pop(top, None)
            if watch is not None:
                observer.unschedule(watch)
                # Unscheduling drops queued file events: report the directory.
                with self._cond:
                    self._buffer.add(name, FileChange(ChangeKind.DELETED, Path(top)))
            return
        self._attach(observer, state, top)

    def _attach(self, observer: BaseObserver, state: _ProjectState, top: str) -> None:
        repo = state.project.repo
        path = repo / top
        if top in state.dir_watches or is_ignored_dir_name(top):
            return
        if path.is_symlink() or not path.is_dir():
            return
        if f"{top}/" in self._ignored(repo, [f"{top}/"]):
            return
        try:
            state.dir_watches[top] = observer.schedule(
                state.handler,
                str(path),
                recursive=True,
                event_filter=_WATCHED_EVENTS,
            )
        except OSError as exc:
            logger.warning("cannot watch new directory %s: %s", path, exc)
            return
        # Files may have been created before the watch existed: report them.
        for current, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if not is_ignored_dir_name(d)]
            for filename in files:
                relative = (Path(current) / filename).relative_to(repo)
                change = translate_file_event(ChangeKind.CREATED, relative)
                if change is not None:
                    with self._cond:
                        self._buffer.add(state.project.name, change)

    def _deliver(self, batch: PendingBatch) -> None:
        project = self._projects[batch.project]
        paths: set[str] = set()
        for change in batch.changes:
            paths.add(change.path.as_posix())
            if change.dest_path is not None:
                paths.add(change.dest_path.as_posix())
        changes = drop_ignored(batch.changes, self._ignored(project.repo, list(paths)))
        if not changes:
            return
        activity = ProjectActivity(
            project=project.name,
            repo=project.repo,
            changes=changes,
            occurred_at=datetime.fromtimestamp(batch.last_event_wall, UTC),
        )
        try:
            self._on_activity(activity)
        except Exception:
            # The callback is foreign code; never let it kill the monitor.
            logger.exception("activity callback failed for %s", project.name)
