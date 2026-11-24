"""Take back the last commit GitGatekeeper made, without losing any work.

``undo`` runs ``git reset --mixed <parent>``: the commit leaves the branch, the
index goes back to the parent and **no file in the working tree is touched**.
It never rewrites anything a remote has seen and never uses ``--hard``.

It refuses, with the reason, whenever the reset could surprise the user: the
commit is not the tip of the branch, it was already pushed, something the user
staged would be dropped, or a merge, rebase or similar operation is under way.
The undone commit stays in the reflog, so ``git reset <oid>`` puts it back.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from gitgatekeeper.core.locking import LockHeldError, RepositoryLock
from gitgatekeeper.git import GitError, detect_operations, find_repository_root, run_git


class UndoError(Exception):
    """The commit cannot be undone safely; the message says why."""


@dataclass(frozen=True)
class UndoResult:
    oid: str
    parent: str


def undo_commit(repo: Path, oid: str, *, lock_dir: Path) -> UndoResult:
    """Undo commit ``oid``, which must be the tip of the checked-out branch."""
    try:
        root = find_repository_root(repo) if repo.is_dir() else None
    except GitError as exc:
        raise UndoError(str(exc)) from exc
    if root is None:
        raise UndoError(f"{repo} is not a Git repository (or no longer exists)")
    try:
        with RepositoryLock(lock_dir, root):
            return _undo(root, oid)
    except LockHeldError:
        raise UndoError(
            "a commit cycle is running for this repository; try again in a moment"
        ) from None
    except GitError as exc:
        raise UndoError(str(exc)) from exc


def _git(root: Path, *args: str) -> str:
    result = run_git(list(args), cwd=root)
    if result.returncode != 0:
        raise UndoError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _undo(root: Path, oid: str) -> UndoResult:
    git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir"))
    operations = detect_operations(git_dir)
    if operations:
        names = ", ".join(op.value for op in operations)
        raise UndoError(f"a {names} is in progress; finish or abort it first")
    if (git_dir / "index.lock").exists():
        raise UndoError("another Git command is running here (index.lock exists)")

    head = run_git(["rev-parse", "--verify", "--quiet", "HEAD"], cwd=root)
    if head.returncode != 0 or head.stdout.strip() != oid:
        raise UndoError(
            f"{oid[:8]} is no longer the latest commit of the current branch; "
            "newer commits sit on top of it, so undo them first with Git"
        )
    if (
        run_git(["rev-parse", "--verify", "--quiet", f"{oid}^2"], cwd=root).returncode
        == 0
    ):
        raise UndoError("that is a merge commit; undo it with Git yourself")
    parent = run_git(["rev-parse", "--verify", "--quiet", f"{oid}^1"], cwd=root)
    if parent.returncode != 0:
        raise UndoError(
            "that is the first commit of the repository; nothing to go back to"
        )
    parent_oid = parent.stdout.strip()

    staged = run_git(["diff", "--cached", "--quiet"], cwd=root)
    if staged.returncode == 1:
        raise UndoError(
            "you have staged changes; commit or unstage them first so undo cannot "
            "drop them"
        )
    if staged.returncode != 0:
        raise UndoError(f"cannot inspect the index: {staged.stderr.strip()}")

    remote = run_git(["branch", "--remotes", "--contains", oid], cwd=root)
    if remote.returncode != 0:
        raise UndoError(f"cannot tell whether it was pushed: {remote.stderr.strip()}")
    if remote.stdout.strip():
        raise UndoError(
            "that commit is already on a remote branch; GitGatekeeper never rewrites "
            f"published history. To take it back use `git revert {oid[:8]}`"
        )

    _git(root, "reset", "--quiet", "--mixed", parent_oid)
    return UndoResult(oid=oid, parent=parent_oid)
