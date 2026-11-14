"""Git CLI integration."""

from gitpilot.git.analyzer import analyze_repository, detect_operations
from gitpilot.git.ignore import find_ignored
from gitpilot.git.models import (
    BranchInfo,
    ChangeType,
    FileStatus,
    Operation,
    RepositorySnapshot,
)
from gitpilot.git.repository import (
    GitError,
    find_repository_root,
    is_git_repository,
    run_git,
)
from gitpilot.git.status_parser import parse_status

__all__ = [
    "BranchInfo",
    "ChangeType",
    "FileStatus",
    "GitError",
    "Operation",
    "RepositorySnapshot",
    "analyze_repository",
    "detect_operations",
    "find_ignored",
    "find_repository_root",
    "is_git_repository",
    "parse_status",
    "run_git",
]
