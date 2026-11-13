"""Git CLI integration."""

from gitpilot.git.ignore import find_ignored
from gitpilot.git.repository import (
    GitError,
    find_repository_root,
    is_git_repository,
    run_git,
)

__all__ = [
    "GitError",
    "find_ignored",
    "find_repository_root",
    "is_git_repository",
    "run_git",
]
