"""Integration tests using real file-system events in temporary repositories."""

from __future__ import annotations

import shutil
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from gitgatekeeper.core.events import ChangeKind, ProjectActivity
from gitgatekeeper.core.monitor import MonitoredProject, RepositoryMonitor

from .conftest import RepoFactory

DEBOUNCE = 0.2
MAX_WAIT = 1.0
TIMEOUT = 8.0


class Collector:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.activities: list[ProjectActivity] = []

    def __call__(self, activity: ProjectActivity) -> None:
        with self._lock:
            self.activities.append(activity)

    def changes(self, project: str) -> set[tuple[str, str]]:
        with self._lock:
            return {
                (c.kind.value, c.path.as_posix())
                for a in self.activities
                if a.project == project
                for c in a.changes
            }

    def paths(self, project: str) -> set[str]:
        return {path for _, path in self.changes(project)}


def wait_until(predicate: Callable[[], bool], timeout: float = TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def make_monitor(collector: Collector, *repos: Path) -> RepositoryMonitor:
    projects = [MonitoredProject(r.name, r) for r in repos]
    return RepositoryMonitor(projects, collector, debounce=DEBOUNCE, max_wait=MAX_WAIT)


@pytest.fixture
def collector() -> Collector:
    return Collector()


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    path = make_repo("alpha")
    (path / "src").mkdir()
    (path / "src" / "existing.py").write_text("print(1)\n")
    (path / "README.md").write_text("hi\n")
    return path


@pytest.fixture
def running(collector: Collector, repo: Path) -> Iterator[RepositoryMonitor]:
    with make_monitor(collector, repo) as monitor:
        yield monitor


def test_detects_create_modify_delete_move(
    running: RepositoryMonitor, collector: Collector, repo: Path
) -> None:
    (repo / "src" / "new.py").write_text("x")
    assert wait_until(lambda: ("created", "src/new.py") in collector.changes("alpha"))

    (repo / "src" / "existing.py").write_text("print(2)\n")
    assert wait_until(
        lambda: ("modified", "src/existing.py") in collector.changes("alpha")
    )

    (repo / "README.md").unlink()
    assert wait_until(lambda: ("deleted", "README.md") in collector.changes("alpha"))

    (repo / "src" / "new.py").rename(repo / "src" / "renamed.py")
    assert wait_until(lambda: ("moved", "src/new.py") in collector.changes("alpha"))
    moved = [
        c for a in collector.activities for c in a.changes if c.kind is ChangeKind.MOVED
    ]
    assert moved[0].dest_path == Path("src/renamed.py")


def test_root_level_files_are_detected(
    running: RepositoryMonitor, collector: Collector, repo: Path
) -> None:
    (repo / "top.txt").write_text("x")
    assert wait_until(lambda: "top.txt" in collector.paths("alpha"))


def test_ignored_and_temporary_paths_are_skipped(
    running: RepositoryMonitor, collector: Collector, repo: Path
) -> None:
    for name in ("node_modules", ".venv", "dist", "build", "__pycache__"):
        (repo / name).mkdir()
        (repo / name / "junk.js").write_text("x")
    (repo / "src" / "node_modules").mkdir()
    (repo / "src" / "node_modules" / "deep.js").write_text("x")
    (repo / "src" / ".existing.py.swp").write_text("x")
    (repo / "src" / "existing.py~").write_text("x")
    (repo / ".git" / "custom_marker").write_text("x")
    (repo / "sentinel.py").write_text("x")  # must arrive, junk must not

    assert wait_until(lambda: "sentinel.py" in collector.paths("alpha"))
    time.sleep(2 * DEBOUNCE)
    assert collector.paths("alpha") == {"sentinel.py"}


def test_gitignore_is_respected(collector: Collector, repo: Path) -> None:
    (repo / ".gitignore").write_text("*.gen\ngenerated/\n")
    (repo / "generated").mkdir()
    with make_monitor(collector, repo):
        (repo / "out.gen").write_text("x")
        (repo / "src" / "b.gen").write_text("x")
        (repo / "generated" / "x.py").write_text("x")
        (repo / "src" / "real.py").write_text("x")
        assert wait_until(lambda: "src/real.py" in collector.paths("alpha"))
        time.sleep(2 * DEBOUNCE)
    assert collector.paths("alpha") == {"src/real.py"}


def test_events_are_coalesced(collector: Collector, repo: Path) -> None:
    # A debounce far longer than the write loop, so a slow machine cannot
    # split the burst into two batches.
    debounce = 1.5
    monitor = RepositoryMonitor(
        [MonitoredProject("alpha", repo)], collector, debounce=debounce, max_wait=30.0
    )
    with monitor:
        target = repo / "src" / "existing.py"
        for i in range(30):
            target.write_text(f"print({i})\n")
        assert wait_until(lambda: collector.paths("alpha") == {"src/existing.py"})
        time.sleep(2 * debounce)
    total = sum(len(a.changes) for a in collector.activities)
    assert total == 1


def test_projects_are_isolated(collector: Collector, make_repo: RepoFactory) -> None:
    a, b = make_repo("a"), make_repo("b")
    for r in (a, b):
        (r / "src").mkdir()
    with make_monitor(collector, a, b):
        (a / "src" / "only_a.py").write_text("x")
        assert wait_until(lambda: "src/only_a.py" in collector.paths("a"))
        (b / "src" / "only_b.py").write_text("x")
        assert wait_until(lambda: "src/only_b.py" in collector.paths("b"))
    assert collector.paths("a") == {"src/only_a.py"}
    assert collector.paths("b") == {"src/only_b.py"}


def test_new_top_level_directory_is_watched(
    running: RepositoryMonitor, collector: Collector, repo: Path
) -> None:
    pkg = repo / "pkg"
    pkg.mkdir()
    (pkg / "early.py").write_text("x")  # written before the watch exists
    assert wait_until(lambda: "pkg/early.py" in collector.paths("alpha"))
    time.sleep(2 * MAX_WAIT)  # let the attach settle, then use the new watch
    (pkg / "late.py").write_text("x")
    assert wait_until(lambda: "pkg/late.py" in collector.paths("alpha"))


def test_recreated_top_level_directory_is_watched_again(
    running: RepositoryMonitor, collector: Collector, repo: Path
) -> None:
    shutil.rmtree(repo / "src")
    # The directory itself is always reported; its files' events can be lost.
    assert wait_until(lambda: ("deleted", "src") in collector.changes("alpha"))
    (repo / "src").mkdir()
    (repo / "src" / "again.py").write_text("x")
    assert wait_until(lambda: "src/again.py" in collector.paths("alpha"))


def test_restart(collector: Collector, repo: Path) -> None:
    monitor = make_monitor(collector, repo)
    monitor.start()
    assert monitor.is_running
    monitor.stop()
    assert not monitor.is_running
    monitor.stop()  # idempotent

    monitor.start()
    try:
        (repo / "src" / "after_restart.py").write_text("x")
        assert wait_until(lambda: "src/after_restart.py" in collector.paths("alpha"))
    finally:
        monitor.stop()


def test_start_twice_is_an_error(collector: Collector, repo: Path) -> None:
    with make_monitor(collector, repo) as monitor, pytest.raises(RuntimeError):
        monitor.start()


def test_stop_flushes_pending_activity(collector: Collector, repo: Path) -> None:
    monitor = RepositoryMonitor(
        [MonitoredProject("alpha", repo)], collector, debounce=30, max_wait=60
    )
    monitor.start()
    (repo / "src" / "late.py").write_text("x")
    time.sleep(0.5)  # raw event reaches the buffer, far from being due
    monitor.stop()
    assert "src/late.py" in collector.paths("alpha")


def test_failing_callback_does_not_kill_monitor(
    repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[str] = []

    def flaky(activity: ProjectActivity) -> None:
        calls.append(activity.changes[0].path.as_posix())
        if len(calls) == 1:
            raise RuntimeError("boom")

    with RepositoryMonitor(
        [MonitoredProject("alpha", repo)], flaky, debounce=DEBOUNCE, max_wait=MAX_WAIT
    ):
        (repo / "src" / "one.py").write_text("x")
        assert wait_until(lambda: len(calls) >= 1)
        (repo / "src" / "two.py").write_text("x")
        assert wait_until(lambda: len(calls) >= 2)
    assert "activity callback failed" in caplog.text


def test_missing_project_does_not_block_others(
    collector: Collector, repo: Path, tmp_path: Path
) -> None:
    ghost = tmp_path / "ghost"
    monitor = RepositoryMonitor(
        [MonitoredProject("ghost", ghost), MonitoredProject("alpha", repo)],
        collector,
        debounce=DEBOUNCE,
        max_wait=MAX_WAIT,
    )
    with monitor:
        assert monitor.watched_projects == ["alpha"]
        assert "ghost" in monitor.errors
        (repo / "src" / "x.py").write_text("x")
        assert wait_until(lambda: "src/x.py" in collector.paths("alpha"))


def test_duplicate_project_names_rejected(
    collector: Collector, repo: Path, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="unique"):
        RepositoryMonitor(
            [MonitoredProject("x", repo), MonitoredProject("x", tmp_path)], collector
        )


def test_slow_callback_does_not_lose_events(repo: Path, collector: Collector) -> None:
    release = threading.Event()

    def slow(activity: ProjectActivity) -> None:
        release.wait(timeout=TIMEOUT)
        collector(activity)

    with RepositoryMonitor(
        [MonitoredProject("alpha", repo)], slow, debounce=DEBOUNCE, max_wait=MAX_WAIT
    ):
        (repo / "src" / "first.py").write_text("x")
        time.sleep(3 * DEBOUNCE)  # first batch is now stuck in the callback
        (repo / "src" / "second.py").write_text("x")
        release.set()
        assert wait_until(
            lambda: {"src/first.py", "src/second.py"} <= collector.paths("alpha")
        )


def test_only_the_root_watch_manages_top_level_directories(
    collector: Collector, repo: Path
) -> None:
    """Regression: a recursive watch also reports its own directory as deleted.

    That duplicate can arrive after the directory was recreated and used to
    drop the new watch. Only events from the root watch may add or drop watches.
    """
    from watchdog.events import DirDeletedEvent

    monitor = make_monitor(collector, repo)
    project = MonitoredProject(repo.name, repo)
    event = DirDeletedEvent(str(repo / "src"))

    monitor._handle_event(project, event, from_root=False)
    assert monitor._requests == []

    monitor._handle_event(project, event, from_root=True)
    assert monitor._requests == [("detach", repo.name, Path("src"))]


def test_removing_a_watched_directory_is_reported_by_itself(
    running: RepositoryMonitor, repo: Path
) -> None:
    """Regression: unscheduling a watch drops its queued file events.

    Deleting a whole top-level directory used to be silent whenever those
    events lost the race; the directory's removal must count as activity.
    """
    running._apply_request("detach", "alpha", Path("src"))
    with running._cond:
        (batch,) = running._buffer.pop_all()
    assert [(c.kind, c.path) for c in batch.changes] == [
        (ChangeKind.DELETED, Path("src"))
    ]
