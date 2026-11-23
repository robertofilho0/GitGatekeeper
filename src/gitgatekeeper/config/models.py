"""Pydantic models describing the GitGatekeeper configuration file."""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_INACTIVITY_MINUTES = 10
MODULE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


DEFAULT_PROTECTED_BRANCHES = ("main", "master")
# Shortly before midnight, so the commit still lands on the day it is for.
DEFAULT_DAILY_COMMIT_TIME = "23:55"
_CLOCK_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _clean_branch_patterns(value: list[str]) -> list[str]:
    cleaned = [item.strip() for item in value]
    if any(not item for item in cleaned):
        raise ValueError("protected branch names must not be blank")
    return cleaned


class ProjectConfig(BaseModel):
    """A single monitored Git project."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    path: Path
    enabled: bool = True
    # ``None`` means "use the global value".
    inactivity_minutes: int | None = Field(default=None, ge=1)
    auto_push: bool | None = None
    # ``None`` means "use the global value".
    protected_branches: list[str] | None = None
    split_commits: bool | None = None
    max_files_per_commit: int | None = Field(default=None, ge=1, le=2000)
    daily_commit: bool | None = None
    require_approval: bool | None = None
    # Optional hand-made map of the project's modules: name -> paths (a folder
    # prefix like "src/billing" or a glob like "app/**/*Invoice*.php"). It
    # refines what GitGatekeeper detects on its own; leave it out to rely on that.
    modules: dict[str, list[str]] = Field(default_factory=dict)
    # Paths (globs, or "dir/") where `password = "..."`-style lines are known to
    # be examples or test values. Only that one heuristic is relaxed there.
    secret_scan_allow: list[str] = Field(default_factory=list)

    @field_validator("modules")
    @classmethod
    def _check_modules(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        cleaned: dict[str, list[str]] = {}
        for name, patterns in value.items():
            if not MODULE_NAME.match(name):
                raise ValueError(
                    f"invalid module name {name!r}: use lowercase letters, "
                    "digits, '.', '_' or '-'"
                )
            if not patterns:
                raise ValueError(f"module {name!r} needs at least one path")
            checked: list[str] = []
            for pattern in patterns:
                pattern = pattern.strip()
                parts = pattern.split("/")
                if not pattern or pattern.startswith("/") or ".." in parts:
                    raise ValueError(
                        f"module {name!r}: paths must be relative to the "
                        f"repository and must not contain '..': {pattern!r}"
                    )
                checked.append(pattern)
            cleaned[name] = checked
        return cleaned

    @field_validator("secret_scan_allow")
    @classmethod
    def _check_allow(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for pattern in value:
            pattern = pattern.strip()
            parts = pattern.split("/")
            if not pattern or pattern.startswith("/") or ".." in parts:
                raise ValueError(
                    "secret_scan_allow paths must be relative to the repository "
                    f"and must not contain '..': {pattern!r}"
                )
            cleaned.append(pattern)
        return cleaned

    @field_validator("protected_branches")
    @classmethod
    def _check_protected(cls, value: list[str] | None) -> list[str] | None:
        return _clean_branch_patterns(value) if value is not None else None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("project name must not be blank")
        return value

    @field_validator("path")
    @classmethod
    def _require_absolute_path(cls, value: Path) -> Path:
        value = value.expanduser()
        if not value.is_absolute():
            raise ValueError(f"project path must be absolute: {value}")
        return value


class AppConfig(BaseModel):
    """Root configuration: global defaults plus the project list."""

    model_config = ConfigDict(extra="forbid")

    inactivity_minutes: int = Field(default=DEFAULT_INACTIVITY_MINUTES, ge=1)
    auto_push: bool = False
    # Branches (names or globs such as "release/*") GitGatekeeper never commits to
    # or pushes to. Set to [] to switch the protection off.
    protected_branches: list[str] = Field(
        default_factory=lambda: list(DEFAULT_PROTECTED_BRANCHES)
    )
    # One commit per module/docs/config group instead of a single commit.
    split_commits: bool = True
    # Safety valve: a cycle with more changed files than this commits nothing.
    max_files_per_commit: int = Field(default=50, ge=1, le=2000)
    # Once a day, at ``daily_commit_time`` (local time), commit the projects
    # you worked on today that have pending changes but no commit yet today.
    daily_commit: bool = True
    daily_commit_time: str = DEFAULT_DAILY_COMMIT_TIME
    # Prepare commits but wait for ``gitgatekeeper approve`` instead of committing.
    require_approval: bool = False
    projects: list[ProjectConfig] = Field(default_factory=list)

    @field_validator("protected_branches")
    @classmethod
    def _check_protected(cls, value: list[str]) -> list[str]:
        return _clean_branch_patterns(value)

    @field_validator("daily_commit_time")
    @classmethod
    def _check_daily_time(cls, value: str) -> str:
        value = value.strip()
        if not _CLOCK_TIME.match(value):
            raise ValueError("daily_commit_time must look like HH:MM (24-hour)")
        return value

    @model_validator(mode="after")
    def _reject_duplicates(self) -> AppConfig:
        names: set[str] = set()
        paths: set[Path] = set()
        for project in self.projects:
            key = project.name.casefold()
            if key in names:
                raise ValueError(f"duplicate project name: {project.name!r}")
            if project.path in paths:
                raise ValueError(f"duplicate project path: {project.path}")
            names.add(key)
            paths.add(project.path)
        return self

    def effective_inactivity_minutes(self, project: ProjectConfig) -> int:
        """Return the inactivity window for ``project`` (override or global)."""
        if project.inactivity_minutes is not None:
            return project.inactivity_minutes
        return self.inactivity_minutes

    def effective_auto_push(self, project: ProjectConfig) -> bool:
        """Return the auto-push flag for ``project`` (override or global)."""
        if project.auto_push is not None:
            return project.auto_push
        return self.auto_push

    def effective_protected_branches(self, project: ProjectConfig) -> list[str]:
        """Return the protected branch patterns for ``project``."""
        if project.protected_branches is not None:
            return project.protected_branches
        return self.protected_branches

    def effective_split_commits(self, project: ProjectConfig) -> bool:
        """Return whether commits are split by area for ``project``."""
        if project.split_commits is not None:
            return project.split_commits
        return self.split_commits

    def effective_max_files(self, project: ProjectConfig) -> int:
        """Return the file limit per cycle for ``project``."""
        if project.max_files_per_commit is not None:
            return project.max_files_per_commit
        return self.max_files_per_commit

    def effective_daily_commit(self, project: ProjectConfig) -> bool:
        """Return whether the end-of-day commit is on for ``project``."""
        if project.daily_commit is not None:
            return project.daily_commit
        return self.daily_commit

    def effective_require_approval(self, project: ProjectConfig) -> bool:
        """Return whether commits wait for approval for ``project``."""
        if project.require_approval is not None:
            return project.require_approval
        return self.require_approval
