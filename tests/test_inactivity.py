from __future__ import annotations

from pathlib import Path

import pytest

from gitgatekeeper.config import AppConfig, ProjectConfig
from gitgatekeeper.core.inactivity import (
    InactivityTracker,
    ProjectState,
    thresholds_from_config,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def tracker(clock: Clock) -> InactivityTracker:
    return InactivityTracker({"a": 600, "b": 600}, clock)


def test_invalid_threshold_rejected(clock: Clock) -> None:
    with pytest.raises(ValueError, match="positive"):
        InactivityTracker({"a": 0}, clock)


def test_unknown_project(tracker: InactivityTracker) -> None:
    with pytest.raises(KeyError, match="unknown project"):
        tracker.record_activity("ghost")
    with pytest.raises(KeyError, match="unknown project"):
        tracker.finish("ghost")


def test_nothing_happens_without_activity(
    tracker: InactivityTracker, clock: Clock
) -> None:
    clock.advance(10_000)
    assert tracker.take_eligible() == []
    assert tracker.next_due_in() is None


def test_eligible_exactly_after_threshold(
    tracker: InactivityTracker, clock: Clock
) -> None:
    tracker.record_activity("a")
    clock.advance(599.9)
    assert tracker.take_eligible() == []
    clock.advance(0.1)
    assert tracker.take_eligible() == ["a"]


def test_new_activity_restarts_countdown(
    tracker: InactivityTracker, clock: Clock
) -> None:
    tracker.record_activity("a")
    clock.advance(500)
    tracker.record_activity("a")  # resets
    clock.advance(500)
    assert tracker.take_eligible() == []  # only 500 s since the last change
    clock.advance(100)
    assert tracker.take_eligible() == ["a"]


def test_thresholds_are_per_project(clock: Clock) -> None:
    tracker = InactivityTracker({"fast": 60, "slow": 600}, clock)
    tracker.record_activity("fast")
    tracker.record_activity("slow")
    clock.advance(60)
    assert tracker.take_eligible() == ["fast"]
    clock.advance(540)
    assert tracker.take_eligible() == ["slow"]


def test_busy_project_does_not_affect_others(
    tracker: InactivityTracker, clock: Clock
) -> None:
    tracker.record_activity("a")
    tracker.record_activity("b")
    for _ in range(20):  # "a" keeps changing, "b" is quiet
        clock.advance(60)
        tracker.record_activity("a")
    assert tracker.take_eligible() == ["b"]


def test_running_project_is_never_handed_out_twice(
    tracker: InactivityTracker, clock: Clock
) -> None:
    tracker.record_activity("a")
    clock.advance(600)
    assert tracker.take_eligible() == ["a"]
    clock.advance(10_000)
    assert tracker.take_eligible() == []  # still running: no overlap
    assert tracker.next_due_in() is None


def test_finish_without_new_activity_goes_idle(
    tracker: InactivityTracker, clock: Clock
) -> None:
    tracker.record_activity("a")
    clock.advance(600)
    tracker.take_eligible()
    tracker.finish("a")
    clock.advance(10_000)
    assert tracker.take_eligible() == []
    assert tracker.snapshot()[0].state is ProjectState.IDLE


def test_activity_during_run_requeues_after_finish(
    tracker: InactivityTracker, clock: Clock
) -> None:
    tracker.record_activity("a")
    clock.advance(600)
    tracker.take_eligible()
    clock.advance(30)
    tracker.record_activity("a")  # user kept working during the run
    assert tracker.take_eligible() == []
    tracker.finish("a")
    assert tracker.snapshot()[0].state is ProjectState.PENDING
    clock.advance(599)
    assert tracker.take_eligible() == []
    clock.advance(1)
    assert tracker.take_eligible() == ["a"]


def test_finish_requires_running(tracker: InactivityTracker) -> None:
    with pytest.raises(RuntimeError, match="not running"):
        tracker.finish("a")
    tracker.record_activity("a")
    with pytest.raises(RuntimeError, match="not running"):
        tracker.finish("a")


def test_age_backdates_activity(clock: Clock) -> None:
    tracker = InactivityTracker({"a": 60}, clock)
    tracker.record_activity("a", age=50)
    assert tracker.next_due_in() == pytest.approx(10)
    clock.advance(10)
    assert tracker.take_eligible() == ["a"]


def test_older_event_never_moves_countdown_backwards(clock: Clock) -> None:
    tracker = InactivityTracker({"a": 60}, clock)
    tracker.record_activity("a")
    clock.advance(30)
    tracker.record_activity("a")  # now = 30
    tracker.record_activity("a", age=25)  # an older timestamp: ignored
    assert tracker.next_due_in() == pytest.approx(60)


def test_negative_age_is_treated_as_now(clock: Clock) -> None:
    tracker = InactivityTracker({"a": 60}, clock)
    tracker.record_activity("a", age=-100)
    assert tracker.next_due_in() == pytest.approx(60)


def test_next_due_in_is_earliest_pending(clock: Clock) -> None:
    tracker = InactivityTracker({"x": 100, "y": 30}, clock)
    tracker.record_activity("x")
    tracker.record_activity("y")
    assert tracker.next_due_in() == pytest.approx(30)
    clock.advance(40)
    assert tracker.next_due_in() == pytest.approx(-10)


def test_snapshot(clock: Clock) -> None:
    tracker = InactivityTracker({"a": 100, "b": 100, "c": 100}, clock)
    tracker.record_activity("a")
    tracker.record_activity("c")
    clock.advance(100)
    tracker.take_eligible()  # a and c are now running
    tracker.record_activity("b")
    clock.advance(40)
    snap = {s.project: s for s in tracker.snapshot()}
    assert snap["a"].state is ProjectState.RUNNING
    assert snap["a"].remaining_seconds is None
    assert snap["b"].state is ProjectState.PENDING
    assert snap["b"].idle_seconds == pytest.approx(40)
    assert snap["b"].remaining_seconds == pytest.approx(60)
    assert snap["b"].threshold_seconds == 100


def test_snapshot_idle_has_no_times(tracker: InactivityTracker) -> None:
    snap = tracker.snapshot()[0]
    assert snap.state is ProjectState.IDLE
    assert snap.idle_seconds is None and snap.remaining_seconds is None


def test_thresholds_from_config() -> None:
    config = AppConfig(
        inactivity_minutes=10,
        projects=[
            ProjectConfig(name="default", path=Path("/tmp/a")),
            ProjectConfig(name="custom", path=Path("/tmp/b"), inactivity_minutes=3),
            ProjectConfig(name="off", path=Path("/tmp/c"), enabled=False),
        ],
    )
    assert thresholds_from_config(config) == {"default": 600.0, "custom": 180.0}
