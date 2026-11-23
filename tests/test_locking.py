from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gitgatekeeper.core.locking import LockHeldError, RepositoryLock, default_state_dir


def test_lock_is_exclusive_for_the_same_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with RepositoryLock(tmp_path / "locks", repo):
        with pytest.raises(LockHeldError), RepositoryLock(tmp_path / "locks", repo):
            pass


def test_different_repositories_do_not_block_each_other(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    with RepositoryLock(tmp_path / "locks", a), RepositoryLock(tmp_path / "locks", b):
        pass


def test_same_name_in_different_places_gets_different_locks(tmp_path: Path) -> None:
    one, two = tmp_path / "x" / "app", tmp_path / "y" / "app"
    one.mkdir(parents=True)
    two.mkdir(parents=True)
    assert (
        RepositoryLock(tmp_path / "l", one).path
        != RepositoryLock(tmp_path / "l", two).path
    )


def test_released_lock_can_be_taken_again(tmp_path: Path) -> None:
    lock = RepositoryLock(tmp_path / "locks", tmp_path)
    with lock:
        pass
    with lock:
        pass


def test_released_even_if_the_body_raises(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError), RepositoryLock(tmp_path / "l", tmp_path):
        raise RuntimeError("boom")
    with RepositoryLock(tmp_path / "l", tmp_path):
        pass


def test_acquiring_twice_is_a_programming_error(tmp_path: Path) -> None:
    lock = RepositoryLock(tmp_path / "locks", tmp_path)
    with lock, pytest.raises(RuntimeError):
        lock.acquire()


def test_release_without_acquire_is_harmless(tmp_path: Path) -> None:
    RepositoryLock(tmp_path / "locks", tmp_path).release()


def test_lock_files_are_private_and_outside_the_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    lock = RepositoryLock(tmp_path / "state" / "locks", repo)
    with lock:
        assert stat.S_IMODE(lock.path.stat().st_mode) == 0o600
        assert stat.S_IMODE(lock.path.parent.stat().st_mode) == 0o700
    assert list(repo.iterdir()) == []


_HOLDER = """
import sys, time
from pathlib import Path
from gitgatekeeper.core.locking import RepositoryLock
lock_dir, repo, marker = map(Path, sys.argv[1:4])
with RepositoryLock(lock_dir, repo):
    marker.write_text("held")
    time.sleep(60)
"""


def test_lock_is_held_across_processes_and_freed_when_the_holder_dies(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "marker"
    import gitgatekeeper

    env = {**os.environ, "PYTHONPATH": str(Path(gitgatekeeper.__file__).parents[1])}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _HOLDER,
            str(tmp_path / "l"),
            str(tmp_path),
            str(marker),
        ],
        env=env,
    )
    try:
        deadline = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "holder process did not take the lock"
        with pytest.raises(LockHeldError), RepositoryLock(tmp_path / "l", tmp_path):
            pass
        proc.kill()  # a crash: no cleanup code runs in the holder
        proc.wait(10)
        with RepositoryLock(tmp_path / "l", tmp_path):
            pass
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_default_state_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("GITGATEKEEPER_STATE_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert default_state_dir() == tmp_path / "xdg" / "gitgatekeeper"
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert (
        default_state_dir() == tmp_path / "home" / ".local" / "state" / "gitgatekeeper"
    )
    monkeypatch.setenv("GITGATEKEEPER_STATE_DIR", str(tmp_path / "custom"))
    assert default_state_dir() == tmp_path / "custom"


def test_os_error_while_locking_does_not_leak_descriptors(tmp_path: Path) -> None:
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(20):
        lock = RepositoryLock(tmp_path / "l", tmp_path)
        with lock:
            pass
        with RepositoryLock(tmp_path / "l", tmp_path):
            with pytest.raises(LockHeldError), RepositoryLock(tmp_path / "l", tmp_path):
                pass
    assert len(os.listdir("/proc/self/fd")) == before
