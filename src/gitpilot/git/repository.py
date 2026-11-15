"""Minimal, read-only Git repository helpers built on the Git CLI."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from collections.abc import Mapping
from pathlib import Path

GIT_TIMEOUT_SECONDS = 10


class GitError(Exception):
    """Raised when the Git CLI is unavailable or a Git call times out."""


def run_git(
    args: list[str],
    cwd: Path,
    input_text: str | None = None,
    timeout: float = GIT_TIMEOUT_SECONDS,
    *,
    new_session: bool = False,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``git <args>`` in ``cwd`` and return the completed process.

    No shell, fixed argv, bounded runtime, never prompts for credentials.
    A non-zero exit status is returned, not raised; callers interpret it.
    ``new_session`` detaches the process from the controlling terminal, so
    nothing it starts (ssh, credential helpers) can prompt on the user's tty.
    ``extra_env`` is added to the sanitised environment for this call only.
    Output is decoded as UTF-8 with ``surrogateescape`` so file names that are
    not valid UTF-8 (legal on Linux) survive a round trip instead of crashing.
    """
    try:
        if new_session:
            return _run_in_own_session(
                args, cwd, input_text, timeout, _git_env(extra_env)
            )
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=timeout,
            check=False,
            env=_git_env(extra_env),
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found in PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {' '.join(args)} timed out in {cwd}") from exc


def _run_in_own_session(
    args: list[str],
    cwd: Path,
    input_text: str | None,
    timeout: float,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Like ``subprocess.run`` but in a new session, killed as a whole on timeout.

    Hooks and ssh started by Git live in the same process group, so a timeout
    must not leave them running behind.
    """
    process = subprocess.Popen(
        ["git", *args],
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def _git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Read-only commands must not grab index.lock behind the user's back.
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
    if extra:
        env.update(extra)
    return env


def find_repository_root(path: Path) -> Path | None:
    """Return the top-level directory of the repository containing ``path``.

    Returns ``None`` if ``path`` is not a directory inside a Git work tree.
    Raises :class:`GitError` if Git itself cannot be run.
    """
    if not path.is_dir():
        return None
    result = run_git(["rev-parse", "--show-toplevel"], cwd=path)
    if result.returncode != 0:
        return None
    top_level = result.stdout.strip()
    return Path(top_level).resolve() if top_level else None


def is_git_repository(path: Path) -> bool:
    """Return True if ``path`` is inside a Git work tree."""
    return find_repository_root(path) is not None
