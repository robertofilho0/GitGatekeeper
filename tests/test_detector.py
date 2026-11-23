"""Detector tests with real threads and small time windows.

Only lower bounds on timing are asserted ("not before X"); "eventually"
conditions use generous timeouts, so the tests stay stable on a loaded machine.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gitgatekeeper.core.detector import InactivityDetector
from gitgatekeeper.core.events import ChangeKind, FileChange, ProjectActivity
from gitgatekeeper.core.inactivity import ProjectState
from gitgatekeeper.core.monitor import MonitoredProject, RepositoryMonitor

from .conftest import RepoFactory

TIMEOUT = 8.0


def wait_until(predicate: Callable[[], bool], timeout: float = TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class Recorder:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls: list[tuple[str, float]] = []

    def __call__(self, project: str) -> None:
        with self._lock:
            self.calls.append((project, time.monotonic()))

    def count(self, project: str) -> int:
        with self._lock:
            return sum(1 for name, _ in self.calls if name == project)


def activity(project: str, age: float = 0.0) -> ProjectActivity:
    return ProjectActivity(
        project=project,
        repo=Path("/tmp") / project,
        changes=(FileChange(ChangeKind.MODIFIED, Path("a.py")),),
        occurred_at=datetime.now(UTC) - timedelta(seconds=age),
    )


def test_invalid_max_workers() -> None:
    with pytest.raises(ValueError):
        InactivityDetector({"a": 1}, lambda _: None, max_workers=0)


def test_fires_only_after_quiet_period() -> None:
    rec = Recorder()
    with InactivityDetector({"a": 0.4}, rec) as detector:
        started = time.monotonic()
        detector.handle_activity(activity("a"))
        assert wait_until(lambda: rec.count("a") == 1)
    assert rec.calls[0][1] - started >= 0.4


def test_continuous_activity_postpones_firing() -> None:
    rec = Recorder()
    with InactivityDetector({"a": 0.5}, rec) as detector:
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            detector.handle_activity(activity("a"))
            time.sleep(0.1)
        assert rec.count("a") == 0  # never quiet for 0.5 s
        assert wait_until(lambda: rec.count("a") == 1)


def test_busy_project_does_not_delay_quiet_one() -> None:
    rec = Recorder()
    with InactivityDetector({"busy": 0.5, "quiet": 0.5}, rec) as detector:
        detector.handle_activity(activity("quiet"))
        end = time.monotonic() + 1.2
        while time.monotonic() < end:
            detector.handle_activity(activity("busy"))
            time.sleep(0.1)
        assert rec.count("quiet") == 1
        assert rec.count("busy") == 0


def test_event_age_shortens_the_wait() -> None:
    rec = Recorder()
    with InactivityDetector({"a": 30.0}, rec) as detector:
        detector.handle_activity(activity("a", age=29.7))  # due in ~0.3 s
        assert wait_until(lambda: rec.count("a") == 1, timeout=3)


def test_unknown_project_raises() -> None:
    with InactivityDetector({"a": 1}, lambda _: None) as detector:
        with pytest.raises(KeyError):
            detector.handle_activity(activity("ghost"))


def test_same_project_never_runs_concurrently() -> None:
    lock = threading.Lock()
    running = 0
    max_running = 0
    runs = 0
    release = threading.Event()

    def slow(_: str) -> None:
        nonlocal running, max_running, runs
        with lock:
            running += 1
            runs += 1
            max_running = max(max_running, running)
        release.wait(timeout=TIMEOUT)
        with lock:
            running -= 1

    with InactivityDetector({"a": 0.2}, slow) as detector:
        detector.handle_activity(activity("a"))
        assert wait_until(lambda: runs == 1)
        # More work arrives while the first run is still going.
        for _ in range(5):
            detector.handle_activity(activity("a"))
            time.sleep(0.15)
        assert runs == 1  # still no overlapping second run
        release.set()
        assert wait_until(lambda: runs == 2)  # queued by the activity during the run
        assert wait_until(lambda: detector.snapshot()[0].state is ProjectState.IDLE)
    assert max_running == 1


def test_different_projects_run_in_parallel() -> None:
    barrier = threading.Barrier(2, timeout=TIMEOUT)
    done: list[str] = []

    def meet(project: str) -> None:
        barrier.wait()  # only passes if both callbacks run at the same time
        done.append(project)

    with InactivityDetector({"a": 0.2, "b": 0.2}, meet) as detector:
        detector.handle_activity(activity("a"))
        detector.handle_activity(activity("b"))
        assert wait_until(lambda: sorted(done) == ["a", "b"])


def test_failing_callback_is_logged_and_detector_survives(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []

    def flaky(project: str) -> None:
        calls.append(project)
        if len(calls) == 1:
            raise RuntimeError("boom")

    with InactivityDetector({"a": 0.2}, flaky) as detector:
        detector.handle_activity(activity("a"))
        assert wait_until(lambda: len(calls) == 1)
        assert wait_until(lambda: detector.snapshot()[0].state is ProjectState.IDLE)
        detector.handle_activity(activity("a"))  # the project can run again
        assert wait_until(lambda: len(calls) == 2)
    assert "analysis failed for a" in caplog.text


def test_stop_waits_for_running_callback() -> None:
    started = threading.Event()
    finished = threading.Event()

    def slow(_: str) -> None:
        started.set()
        time.sleep(0.5)
        finished.set()

    detector = InactivityDetector({"a": 0.1}, slow)
    detector.start()
    detector.handle_activity(activity("a"))
    assert started.wait(TIMEOUT)
    detector.stop()
    assert finished.is_set()  # stop() did not abandon the run half-way
    assert not detector.is_running


def test_stop_drops_pending_projects_and_is_idempotent() -> None:
    rec = Recorder()
    detector = InactivityDetector({"a": 30.0}, rec)
    detector.start()
    detector.handle_activity(activity("a"))
    detector.stop()
    detector.stop()
    assert rec.count("a") == 0


def test_restart() -> None:
    rec = Recorder()
    detector = InactivityDetector({"a": 0.2}, rec)
    detector.start()
    with pytest.raises(RuntimeError):
        detector.start()
    detector.stop()
    detector.start()
    try:
        detector.handle_activity(activity("a"))
        assert wait_until(lambda: rec.count("a") == 1)
    finally:
        detector.stop()


def test_record_activity_for_startup_scan() -> None:
    rec = Recorder()
    with InactivityDetector({"a": 0.2}, rec) as detector:
        detector.record_activity("a")
        assert wait_until(lambda: rec.count("a") == 1)


def test_with_real_monitor_end_to_end(make_repo: RepoFactory) -> None:
    """Monitor -> detector: a real file change makes only that project eligible."""
    changed = make_repo("changed")
    untouched = make_repo("untouched")
    for repo in (changed, untouched):
        (repo / "src").mkdir()

    rec = Recorder()
    detector = InactivityDetector({"changed": 1.0, "untouched": 1.0}, rec)
    monitor = RepositoryMonitor(
        [
            MonitoredProject("changed", changed),
            MonitoredProject("untouched", untouched),
        ],
        detector.handle_activity,
        debounce=0.2,
        max_wait=1.0,
    )
    with detector, monitor:
        (changed / "src" / "work.py").write_text("x")
        assert wait_until(lambda: rec.count("changed") == 1)
        time.sleep(1.5)  # long enough for the other project to fire, if it were to
    assert rec.count("untouched") == 0
    assert rec.count("changed") == 1
