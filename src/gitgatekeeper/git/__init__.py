"""Git CLI integration."""

from gitgatekeeper.git.analyzer import analyze_repository, detect_operations
from gitgatekeeper.git.diff import DiffSummary, FileDiff, read_staged_diff
from gitgatekeeper.git.ignore import find_ignored
from gitgatekeeper.git.models import (
    BranchInfo,
    ChangeType,
    FileStatus,
    Operation,
    RepositorySnapshot,
)
from gitgatekeeper.git.repository import (
    GitError,
    find_repository_root,
    is_git_repository,
    run_git,
)
from gitgatekeeper.git.secrets import SecretFinding, scan_lines
from gitgatekeeper.git.sensitive import is_sensitive_path
from gitgatekeeper.git.status_parser import parse_status

__all__ = [
    "BranchInfo",
    "ChangeType",
    "DiffSummary",
    "FileDiff",
    "FileStatus",
    "GitError",
    "Operation",
    "RepositorySnapshot",
    "SecretFinding",
    "analyze_repository",
    "detect_operations",
    "find_ignored",
    "find_repository_root",
    "is_git_repository",
    "is_sensitive_path",
    "parse_status",
    "read_staged_diff",
    "run_git",
    "scan_lines",
]
