"""Core domain logic.

``gitpilot.core.service`` is deliberately not re-exported here: it depends on
``gitpilot.storage``, which itself imports this package.
"""

from gitpilot.core.commit_engine import (
    CommitEngine,
    CommitResult,
    Outcome,
    Reason,
    select_files,
)
from gitpilot.core.instance import AlreadyRunningError, InstanceLock
from gitpilot.core.locking import LockHeldError, RepositoryLock, default_state_dir
from gitpilot.core.project_manager import (
    ProjectError,
    ProjectManager,
    ProjectStatus,
)
from gitpilot.core.push_engine import PushEngine, PushOutcome, PushReason, PushResult

__all__ = [
    "AlreadyRunningError",
    "InstanceLock",
    "CommitEngine",
    "CommitResult",
    "LockHeldError",
    "Outcome",
    "ProjectError",
    "ProjectManager",
    "ProjectStatus",
    "PushEngine",
    "PushOutcome",
    "PushReason",
    "PushResult",
    "Reason",
    "RepositoryLock",
    "default_state_dir",
    "select_files",
]
