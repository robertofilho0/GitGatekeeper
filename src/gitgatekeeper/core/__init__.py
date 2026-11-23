"""Core domain logic.

``gitgatekeeper.core.service`` is deliberately not re-exported here: it depends on
``gitgatekeeper.storage``, which itself imports this package.
"""

from gitgatekeeper.core.commit_engine import (
    CommitEngine,
    CommitResult,
    Outcome,
    Reason,
    select_files,
)
from gitgatekeeper.core.instance import AlreadyRunningError, InstanceLock
from gitgatekeeper.core.locking import LockHeldError, RepositoryLock, default_state_dir
from gitgatekeeper.core.project_manager import (
    ProjectError,
    ProjectManager,
    ProjectStatus,
)
from gitgatekeeper.core.push_engine import (
    PushEngine,
    PushOutcome,
    PushReason,
    PushResult,
)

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
