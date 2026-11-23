"""Helpers shared by the diff and commit-message tests."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from gitgatekeeper.git import ChangeType, FileDiff


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ},
    )


def write(repo: Path, name: str, text: str) -> Path:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def commit_all(repo: Path, message: str = "c") -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)


def fd(
    path: str,
    status: ChangeType = ChangeType.MODIFIED,
    *,
    add: Sequence[str] = (),
    rem: Sequence[str] = (),
    old_path: str | None = None,
    binary: bool = False,
    sensitive: bool = False,
    content: bool = True,
) -> FileDiff:
    """Build a FileDiff; counts follow the given lines."""
    return FileDiff(
        path=path,
        status=status,
        added=None if binary else len(add),
        removed=None if binary else len(rem),
        old_path=old_path,
        binary=binary,
        sensitive=sensitive,
        content_read=content and not binary and not sensitive,
        added_lines=tuple(add),
        removed_lines=tuple(rem),
    )
