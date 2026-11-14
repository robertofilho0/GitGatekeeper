"""Minimal, read-only Git repository helpers built on the Git CLI."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

GIT_TIMEOUT_SECONDS = 10


class GitError(Exception):
    """Raised when the Git CLI is unavailable or a Git call times out."""


def run_git(
    args: list[str],
    cwd: Path,
    input_text: str | None = None,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run ``git <args>`` in ``cwd`` and return the completed process.

    No shell, fixed argv, bounded runtime, never prompts for credentials.
    A non-zero exit status is returned, not raised; callers interpret it.
    Output is decoded as UTF-8 with ``surrogateescape`` so file names that are
    not valid UTF-8 (legal on Linux) survive a round trip instead of crashing.
    """
    try:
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
            env=_git_env(),
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found in PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {' '.join(args)} timed out in {cwd}") from exc


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Read-only commands must not grab index.lock behind the user's back.
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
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
