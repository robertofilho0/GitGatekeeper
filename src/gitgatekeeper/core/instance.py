"""Single running instance of GitGatekeeper, and a safe way to stop it.

The running service holds an exclusive ``flock`` on ``gitgatekeeper.pid`` inside the
state directory and writes its pid there. The kernel drops the lock when the
process dies, so a crash never leaves a stale "running" state, and a second
``start`` is refused while the first is alive.

``stop`` only signals a process that holds that lock *and* looks like GitGatekeeper,
and it sends SIGTERM only: GitGatekeeper never escalates to SIGKILL on its own.
"""

from __future__ import annotations

import fcntl
import os
import signal
import time
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from types import TracebackType

PID_FILE_NAME = "gitgatekeeper.pid"
DEFAULT_STOP_TIMEOUT_SECONDS = 30.0


class AlreadyRunningError(Exception):
    def __init__(self, pid: int) -> None:
        super().__init__(
            f"GitGatekeeper is already running (pid {pid})"
            if pid
            else "GitGatekeeper is already running"
        )
        self.pid = pid


class InstanceLock:
    """Exclusive, crash-safe claim on "the" GitGatekeeper instance of a state dir."""

    def __init__(self, state_dir: Path) -> None:
        self._path = state_dir / PID_FILE_NAME
        self._fd: int | None = None

    @property
    def path(self) -> Path:
        return self._path

    def acquire(self) -> None:
        if self._fd is not None:
            raise RuntimeError("instance lock already acquired")
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pid = _read_pid(fd)
            os.close(fd)
            raise AlreadyRunningError(pid) from None
        except BaseException:
            os.close(fd)
            raise
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            os.ftruncate(self._fd, 0)
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> InstanceLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()


def _read_pid(fd: int) -> int:
    try:
        text = os.pread(fd, 32, 0).decode("ascii", "replace").strip()
        return int(text) if text.isdigit() else 0
    except OSError:
        return 0


def running_pid(state_dir: Path) -> int | None:
    """Pid of the running instance (``0`` if unknown), or ``None`` if none runs."""
    path = state_dir / PID_FILE_NAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return _read_pid(fd)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def looks_like_gitgatekeeper(pid: int) -> bool:
    """True if process ``pid`` was started as GitGatekeeper (script, module or code)."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    args = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
    if not args:
        return False
    if Path(args[0]).name.lower() == "gitgatekeeper":
        return True
    # A mere mention is not enough: a folder called "GitGatekeeper" (a venv, a
    # checkout) appears in the paths of unrelated programs such as pytest.
    # Only the entry point itself, ``-m gitgatekeeper...`` or ``-c`` code count.
    for previous, arg in zip(args, args[1:], strict=False):
        if previous in ("-m", "-c") and "gitgatekeeper" in arg.lower():
            return True
        if Path(arg).name.lower() in ("gitgatekeeper", "gitgatekeeper.py"):
            return True
    return False


class StopOutcome(StrEnum):
    NOT_RUNNING = "not-running"
    STOPPED = "stopped"
    TIMEOUT = "timeout"
    REFUSED = "refused"  # the pid in the file is not a GitGatekeeper process
    NO_PERMISSION = "no-permission"


class SignalOutcome(StrEnum):
    NOT_RUNNING = "not-running"
    SENT = "sent"
    REFUSED = "refused"  # the pid in the file is not a GitGatekeeper process
    NO_PERMISSION = "no-permission"


def signal_running(
    state_dir: Path,
    signum: int,
    *,
    signaller: Callable[[int, int], None] = os.kill,
) -> tuple[SignalOutcome, int | None]:
    """Send ``signum`` to the running instance, after the same checks as a stop."""
    pid = running_pid(state_dir)
    if pid is None:
        return SignalOutcome.NOT_RUNNING, None
    if pid <= 1 or not looks_like_gitgatekeeper(pid):
        return SignalOutcome.REFUSED, pid
    try:
        signaller(pid, signum)
    except ProcessLookupError:
        return SignalOutcome.NOT_RUNNING, pid
    except PermissionError:
        return SignalOutcome.NO_PERMISSION, pid
    return SignalOutcome.SENT, pid


def stop_running(
    state_dir: Path,
    *,
    timeout: float = DEFAULT_STOP_TIMEOUT_SECONDS,
    poll_interval: float = 0.1,
    signaller: Callable[[int, int], None] = os.kill,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[StopOutcome, int | None]:
    """Ask the running instance to stop (SIGTERM) and wait for it to finish."""
    pid = running_pid(state_dir)
    if pid is None:
        return StopOutcome.NOT_RUNNING, None
    if pid <= 1 or not looks_like_gitgatekeeper(pid):
        return StopOutcome.REFUSED, pid
    try:
        signaller(pid, signal.SIGTERM)
    except ProcessLookupError:
        return StopOutcome.STOPPED, pid
    except PermissionError:
        return StopOutcome.NO_PERMISSION, pid
    deadline = clock() + timeout
    while clock() < deadline:
        if running_pid(state_dir) is None:
            return StopOutcome.STOPPED, pid
        sleep(poll_interval)
    return (
        StopOutcome.STOPPED if running_pid(state_dir) is None else StopOutcome.TIMEOUT,
        pid,
    )
