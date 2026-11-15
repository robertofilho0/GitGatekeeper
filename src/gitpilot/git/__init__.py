"""Git CLI integration."""

from gitpilot.git.analyzer import analyze_repository, detect_operations
from gitpilot.git.diff import DiffSummary, FileDiff, read_staged_diff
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
from gitpilot.git.secrets import SecretFinding, scan_lines
from gitpilot.git.sensitive import is_sensitive_path
from gitpilot.git.status_parser import parse_status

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
