"""Single-instance lock and the safe `stop`."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from gitgatekeeper.core.instance import (
    AlreadyRunningError,
    InstanceLock,
    StopOutcome,
    looks_like_gitgatekeeper,
    running_pid,
    stop_running,
)


def test_nothing_running_by_default(tmp_path: Path) -> None:
    assert running_pid(tmp_path) is None
    assert stop_running(tmp_path) == (StopOutcome.NOT_RUNNING, None)


def test_lock_records_pid_and_is_exclusive(tmp_path: Path) -> None:
    with InstanceLock(tmp_path):
        assert running_pid(tmp_path) == os.getpid()
        with pytest.raises(AlreadyRunningError) as caught:
            InstanceLock(tmp_path).acquire()
        assert caught.value.pid == os.getpid()
    assert running_pid(tmp_path) is None


def test_lock_can_be_reacquired_after_release(tmp_path: Path) -> None:
    lock = InstanceLock(tmp_path)
    lock.acquire()
    lock.release()
    lock.release()  # idempotent
    with InstanceLock(tmp_path):
        assert running_pid(tmp_path) == os.getpid()


def test_double_acquire_on_same_object_is_an_error(tmp_path: Path) -> None:
    with InstanceLock(tmp_path) as lock, pytest.raises(RuntimeError):
        lock.acquire()


def test_state_dir_and_pid_file_are_private(tmp_path: Path) -> None:
    state = tmp_path / "new" / "state"
    with InstanceLock(state) as lock:
        assert (lock.path.stat().st_mode & 0o777) == 0o600
        assert (state.stat().st_mode & 0o777) == 0o700


def test_a_stale_pid_file_does_not_count_as_running(tmp_path: Path) -> None:
    (tmp_path / "gitgatekeeper.pid").write_text("999999\n")
    assert running_pid(tmp_path) is None
    with InstanceLock(tmp_path):  # a crashed run never blocks the next one
        assert running_pid(tmp_path) == os.getpid()


def test_lock_dies_with_the_process(tmp_path: Path) -> None:
    code = textwrap.dedent(
        """
        import sys, time
        from pathlib import Path
        from gitgatekeeper.core.instance import InstanceLock
        InstanceLock(Path(sys.argv[1])).acquire()
        print("ready", flush=True)
        time.sleep(60)
        """
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "ready"
        assert running_pid(tmp_path) == child.pid
        with pytest.raises(AlreadyRunningError):
            InstanceLock(tmp_path).acquire()
    finally:
        child.kill()
        child.wait()
        assert child.stdout is not None
        child.stdout.close()
    assert running_pid(tmp_path) is None


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["/home/u/.venv/bin/gitgatekeeper", "start"], True),
        (["/usr/bin/python3", "/home/u/.venv/bin/gitgatekeeper", "start"], True),
        (["python", "-m", "gitgatekeeper.cli.main", "start"], True),
        (["/usr/bin/sleep", "100"], False),
        (["vim", "notes.txt"], False),
        (["python", "-c", "from gitgatekeeper.cli.main import app; app()"], True),
        # unrelated programs that merely live under a folder named GitGatekeeper
        (
            [
                "/home/u/Agents/GitGatekeeper/.venv/bin/python",
                "/home/u/Agents/GitGatekeeper/.venv/bin/pytest",
                "-q",
            ],
            False,
        ),
        (["python", "-m", "pytest", "/home/u/GitGatekeeper/tests"], False),
        (["vim", "/home/u/GitGatekeeper/README.md"], False),
    ],
)
def test_looks_like_gitgatekeeper(
    argv: list[str], expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = b"\0".join(a.encode() for a in argv) + b"\0"
    real_read_bytes = Path.read_bytes

    def fake(self: Path) -> bytes:
        return raw if str(self) == "/proc/4242/cmdline" else real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fake)
    assert looks_like_gitgatekeeper(4242) is expected


def test_unknown_process_is_not_gitgatekeeper() -> None:
    assert looks_like_gitgatekeeper(2**22 + 12345) is False


def test_stop_refuses_a_process_that_is_not_gitgatekeeper(tmp_path: Path) -> None:
    # This test process holds the lock, but pytest does not look like GitGatekeeper.
    sent: list[tuple[int, int]] = []
    with InstanceLock(tmp_path):
        outcome, pid = stop_running(
            tmp_path, signaller=lambda p, s: sent.append((p, s))
        )
    assert (outcome, pid) == (StopOutcome.REFUSED, os.getpid())
    assert sent == []


def test_stop_refuses_pid_zero_and_one(tmp_path: Path) -> None:
    (tmp_path / "gitgatekeeper.pid").write_text("1\n")
    fd = os.open(tmp_path / "gitgatekeeper.pid", os.O_RDWR)
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        sent: list[int] = []
        outcome, _ = stop_running(tmp_path, signaller=lambda p, s: sent.append(p))
        assert outcome is StopOutcome.REFUSED
        assert sent == []
    finally:
        os.close(fd)


def _fake_gitgatekeeper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "gitgatekeeper.core.instance.looks_like_gitgatekeeper", lambda pid: True
    )


def test_stop_sends_sigterm_only_and_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_gitgatekeeper(monkeypatch)
    sent: list[tuple[int, int]] = []
    now = [0.0]
    lock = InstanceLock(tmp_path)
    lock.acquire()

    def sleep(seconds: float) -> None:
        now[0] += seconds
        if now[0] >= 0.3:
            lock.release()  # the "service" finally exits

    outcome, pid = stop_running(
        tmp_path,
        signaller=lambda p, s: sent.append((p, s)),
        sleep=sleep,
        clock=lambda: now[0],
    )
    assert (outcome, pid) == (StopOutcome.STOPPED, os.getpid())
    assert sent == [(os.getpid(), signal.SIGTERM)]


def test_stop_times_out_without_escalating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_gitgatekeeper(monkeypatch)
    sent: list[int] = []
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    with InstanceLock(tmp_path):
        outcome, _ = stop_running(
            tmp_path,
            timeout=1.0,
            signaller=lambda p, s: sent.append(s),
            sleep=sleep,
            clock=lambda: now[0],
        )
    assert outcome is StopOutcome.TIMEOUT
    assert sent == [signal.SIGTERM]  # never SIGKILL


def test_stop_reports_missing_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_gitgatekeeper(monkeypatch)

    def deny(pid: int, sig: int) -> None:
        raise PermissionError

    with InstanceLock(tmp_path):
        outcome, _ = stop_running(tmp_path, signaller=deny)
    assert outcome is StopOutcome.NO_PERMISSION


def test_stop_treats_a_vanished_process_as_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_gitgatekeeper(monkeypatch)

    def gone(pid: int, sig: int) -> None:
        raise ProcessLookupError

    with InstanceLock(tmp_path):
        outcome, _ = stop_running(tmp_path, signaller=gone)
    assert outcome is StopOutcome.STOPPED


def test_stop_is_quick_when_the_process_exits_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_gitgatekeeper(monkeypatch)
    lock = InstanceLock(tmp_path)
    lock.acquire()
    started = time.monotonic()
    outcome, _ = stop_running(
        tmp_path, signaller=lambda p, s: lock.release(), poll_interval=0.01
    )
    assert outcome is StopOutcome.STOPPED
    assert time.monotonic() - started < 2
