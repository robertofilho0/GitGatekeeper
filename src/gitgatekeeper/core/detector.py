"""Threaded inactivity detector.

Wraps :class:`InactivityTracker` with a worker thread that sleeps until the
next project becomes eligible, then runs ``on_eligible(project)`` on a small
thread pool. Different projects run in parallel; the same project never runs
twice at once (the tracker keeps it ``RUNNING`` until the callback returns).

The detector's :meth:`handle_activity` can be passed straight to
:class:`RepositoryMonitor` as its ``on_activity`` callback.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from gitgatekeeper.core.events import ProjectActivity
from gitgatekeeper.core.inactivity import InactivitySnapshot, InactivityTracker

logger = logging.getLogger(__name__)

EligibleCallback = Callable[[str], None]

DEFAULT_MAX_WORKERS = 4
STOP_JOIN_TIMEOUT_SECONDS = 5.0


class InactivityDetector:
    """Calls ``on_eligible(project)`` once a project has been quiet long enough.

    An exception raised by the callback is logged with its traceback and does
    not stop the detector; the project simply returns to idle.
    """

    def __init__(
        self,
        thresholds: Mapping[str, float],
        on_eligible: EligibleCallback,
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be at least 1")
        self._thresholds = dict(thresholds)
        self._on_eligible = on_eligible
        self._max_workers = max_workers
        self._clock = clock
        self._wall_clock = wall_clock

        self._lifecycle_lock = threading.Lock()
        self._cond = threading.Condition()
        self._tracker = InactivityTracker(self._thresholds, clock)
        self._stopping = False
        self._worker: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None

    # -- public API ------------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self._worker is not None

    def handle_activity(self, activity: ProjectActivity) -> None:
        """Register a monitor batch. Raises ``KeyError`` for unknown projects."""
        age = self._age_seconds(activity.occurred_at)
        with self._cond:
            self._tracker.record_activity(activity.project, age=age)
            self._cond.notify()

    def record_activity(self, project: str) -> None:
        """Register activity that happened just now (e.g. a startup scan)."""
        with self._cond:
            self._tracker.record_activity(project)
            self._cond.notify()

    def snapshot(self) -> list[InactivitySnapshot]:
        with self._cond:
            return self._tracker.snapshot()

    def start(self) -> None:
        """Start the detector. May be called again after :meth:`stop`."""
        with self._lifecycle_lock:
            if self._worker is not None:
                raise RuntimeError("detector is already running")
            with self._cond:
                self._tracker = InactivityTracker(self._thresholds, self._clock)
                self._stopping = False
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers, thread_name_prefix="gitgatekeeper-run"
            )
            self._worker = threading.Thread(
                target=self._run, name="gitgatekeeper-inactivity", daemon=True
            )
            self._worker.start()

    def stop(self) -> None:
        """Stop the detector, letting any callback that is running finish.

        Projects still waiting out their quiet period are dropped. Idempotent.
        """
        with self._lifecycle_lock:
            worker, executor = self._worker, self._executor
            if worker is None or executor is None:
                return
            with self._cond:
                self._stopping = True
                self._cond.notify_all()
            worker.join(timeout=STOP_JOIN_TIMEOUT_SECONDS)
            executor.shutdown(wait=True)  # never abandon a run half-way
            self._worker = None
            self._executor = None

    def __enter__(self) -> InactivityDetector:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # -- internals -------------------------------------------------------
    def _age_seconds(self, occurred_at: datetime) -> float:
        return max(self._wall_clock() - occurred_at.timestamp(), 0.0)

    def _run(self) -> None:
        executor = self._executor
        assert executor is not None
        while True:
            with self._cond:
                while not self._stopping:
                    due = self._tracker.next_due_in()
                    if due is not None and due <= 0:
                        break
                    self._cond.wait(timeout=due)
                if self._stopping:
                    return
                eligible = self._tracker.take_eligible()
            for project in eligible:
                executor.submit(self._execute, project)

    def _execute(self, project: str) -> None:
        try:
            self._on_eligible(project)
        except Exception:
            # The callback is foreign code; never let it kill the detector.
            logger.exception("analysis failed for %s", project)
        finally:
            with self._cond:
                self._tracker.finish(project)
                self._cond.notify()
