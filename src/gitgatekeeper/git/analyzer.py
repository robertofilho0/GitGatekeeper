"""Read-only analysis of a repository's current state.

Nothing here writes to the repository: it only runs ``git status`` and
``git rev-parse`` and looks for marker files in the Git directory.
"""

from __future__ import annotations

from pathlib import Path

from gitgatekeeper.git.models import Operation, RepositorySnapshot
from gitgatekeeper.git.repository import GitError, find_repository_root, run_git
from gitgatekeeper.git.status_parser import parse_status

# Large repositories on a cold disk cache can take a while to stat.
STATUS_TIMEOUT_SECONDS = 30.0


def detect_operations(git_dir: Path) -> tuple[Operation, ...]:
    """Detect multi-step operations in progress from marker files in ``git_dir``."""
    found: set[Operation] = set()

    if (git_dir / "MERGE_HEAD").exists():
        found.add(Operation.MERGE)
    if (git_dir / "rebase-merge").is_dir():
        found.add(Operation.REBASE)
    if (git_dir / "rebase-apply").is_dir():
        if (git_dir / "rebase-apply" / "applying").exists():
            found.add(Operation.APPLY_MAILBOX)
        else:
            found.add(Operation.REBASE)
    if (git_dir / "CHERRY_PICK_HEAD").exists():
        found.add(Operation.CHERRY_PICK)
    if (git_dir / "REVERT_HEAD").exists():
        found.add(Operation.REVERT)
    if (git_dir / "BISECT_LOG").exists():
        found.add(Operation.BISECT)
    if (git_dir / "sequencer").is_dir():
        # A multi-commit cherry-pick/revert between two steps leaves only this.
        found.add(_sequencer_operation(git_dir / "sequencer" / "todo"))

    return tuple(op for op in Operation if op in found)


def _sequencer_operation(todo: Path) -> Operation:
    try:
        text = todo.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return Operation.CHERRY_PICK  # unknown: either way, it blocks commits
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            first = line.split()[0]
            return (
                Operation.REVERT if first in {"revert", "r"} else Operation.CHERRY_PICK
            )
    return Operation.CHERRY_PICK


def analyze_repository(repo: Path) -> RepositorySnapshot:
    """Return a snapshot of the repository containing ``repo``.

    Raises :class:`GitError` if ``repo`` is not a usable work tree or Git fails.
    """
    root = find_repository_root(repo)
    if root is None:
        raise GitError(f"not a Git repository: {repo}")

    git_dir = _absolute_git_dir(root)
    status = run_git(
        ["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"],
        cwd=root,
        timeout=STATUS_TIMEOUT_SECONDS,
    )
    if status.returncode != 0:
        raise GitError(
            f"git status failed in {root} (exit {status.returncode}): "
            f"{status.stderr.strip()}"
        )
    branch, files = parse_status(status.stdout)
    return RepositorySnapshot(
        root=root,
        branch=branch,
        files=files,
        operations=detect_operations(git_dir),
        index_locked=(git_dir / "index.lock").exists(),
    )


def _absolute_git_dir(root: Path) -> Path:
    result = run_git(["rev-parse", "--absolute-git-dir"], cwd=root)
    if result.returncode != 0:
        raise GitError(
            f"cannot locate the Git directory of {root}: {result.stderr.strip()}"
        )
    return Path(result.stdout.strip())
