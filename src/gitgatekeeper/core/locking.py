"""Per-repository exclusive lock shared by threads and processes.

Backed by ``flock`` on a file kept in GitGatekeeper's own state directory, never
inside the repository. The kernel drops the lock when its holder exits or
crashes, so a restart cannot be blocked by a stale lock.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
from pathlib import Path
from types import TracebackType


class LockHeldError(Exception):
    """Another thread or process is already working on this repository."""


def default_state_dir() -> Path:
    """Where GitGatekeeper keeps runtime state (lock files, later the history).

    ``$GITGATEKEEPER_STATE_DIR``, else ``$XDG_STATE_HOME/gitgatekeeper``, else
    ``~/.local/state/gitgatekeeper``.
    """
    override = os.environ.get("GITGATEKEEPER_STATE_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    return root / "gitgatekeeper"


class RepositoryLock:
    """Context manager taking a non-blocking exclusive lock for one repository."""

    def __init__(self, lock_dir: Path, repo: Path, purpose: str = "commit") -> None:
        """``purpose`` separates independent activities on one repository, so a
        slow push does not stop the next commit (and vice versa)."""
        resolved = repo.resolve()
        digest = hashlib.sha256(str(resolved).encode("utf-8", "surrogateescape"))
        stem = f"{resolved.name or 'repo'}-{digest.hexdigest()[:16]}"
        suffix = "" if purpose == "commit" else f".{purpose}"
        self._path = lock_dir / f"{stem}{suffix}.lock"
        self._fd: int | None = None

    @property
    def path(self) -> Path:
        return self._path

    def acquire(self) -> None:
        if self._fd is not None:
            raise RuntimeError("lock already acquired")
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise LockHeldError(f"repository is locked: {self._path}") from None
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> RepositoryLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()
