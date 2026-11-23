from __future__ import annotations

from pathlib import Path

import pytest

from gitgatekeeper.core.buffer import ChangeBuffer, merge_changes
from gitgatekeeper.core.events import ChangeKind, FileChange


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def change(kind: ChangeKind, name: str = "a.py") -> FileChange:
    return FileChange(kind, Path(name))


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def buf(clock: Clock) -> ChangeBuffer:
    return ChangeBuffer(debounce=2, max_wait=10, clock=clock, wall_clock=clock)


def test_invalid_arguments() -> None:
    with pytest.raises(ValueError):
        ChangeBuffer(0, 1)
    with pytest.raises(ValueError):
        ChangeBuffer(5, 1)


def test_nothing_pending(buf: ChangeBuffer) -> None:
    assert buf.next_due_in() is None
    assert buf.pop_due() == []


def test_debounce_restarts_on_new_event(buf: ChangeBuffer, clock: Clock) -> None:
    buf.add("p", change(ChangeKind.MODIFIED))
    clock.now += 1.5
    assert buf.pop_due() == []
    buf.add("p", change(ChangeKind.MODIFIED, "b.py"))  # resets the quiet period
    clock.now += 1.5
    assert buf.pop_due() == []
    clock.now += 0.6
    (batch,) = buf.pop_due()
    assert {c.path.name for c in batch.changes} == {"a.py", "b.py"}
    assert len(buf) == 0


def test_max_wait_bounds_continuous_activity(buf: ChangeBuffer, clock: Clock) -> None:
    buf.add("p", change(ChangeKind.MODIFIED))
    for _ in range(12):  # an event every second, forever
        clock.now += 1
        buf.add("p", change(ChangeKind.MODIFIED))
    assert len(buf.pop_due()) == 1


def test_projects_are_independent(buf: ChangeBuffer, clock: Clock) -> None:
    buf.add("a", change(ChangeKind.MODIFIED))
    clock.now += 1.5
    buf.add("b", change(ChangeKind.MODIFIED))
    clock.now += 0.6  # only "a" is quiet long enough
    (batch,) = buf.pop_due()
    assert batch.project == "a"
    assert len(buf) == 1


def test_next_due_in(buf: ChangeBuffer, clock: Clock) -> None:
    buf.add("p", change(ChangeKind.MODIFIED))
    assert buf.next_due_in() == pytest.approx(2.0)
    clock.now += 3
    assert buf.next_due_in() == pytest.approx(-1.0)


def test_same_path_is_coalesced(buf: ChangeBuffer, clock: Clock) -> None:
    for _ in range(50):
        buf.add("p", change(ChangeKind.MODIFIED))
    clock.now += 3
    (batch,) = buf.pop_due()
    assert len(batch.changes) == 1


def test_create_then_delete_cancels_out(buf: ChangeBuffer) -> None:
    buf.add("p", change(ChangeKind.CREATED))
    buf.add("p", change(ChangeKind.DELETED))
    assert len(buf) == 0
    assert buf.pop_all() == []


def test_discard_and_pop_all(buf: ChangeBuffer) -> None:
    buf.add("a", change(ChangeKind.MODIFIED))
    buf.add("b", change(ChangeKind.MODIFIED))
    buf.discard("a")
    assert [b.project for b in buf.pop_all()] == ["b"]


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (ChangeKind.CREATED, ChangeKind.MODIFIED, ChangeKind.CREATED),
        (ChangeKind.DELETED, ChangeKind.CREATED, ChangeKind.MODIFIED),
        (ChangeKind.MODIFIED, ChangeKind.DELETED, ChangeKind.DELETED),
        (ChangeKind.MODIFIED, ChangeKind.MODIFIED, ChangeKind.MODIFIED),
    ],
)
def test_merge_rules(old: ChangeKind, new: ChangeKind, expected: ChangeKind) -> None:
    merged = merge_changes(change(old), change(new))
    assert merged is not None and merged.kind is expected
