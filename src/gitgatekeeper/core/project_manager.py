"""Registration and lifecycle management of monitored projects."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from gitgatekeeper.config import (
    AppConfig,
    ConfigError,
    ProjectConfig,
    load_config,
    save_config,
)
from gitgatekeeper.git.repository import find_repository_root


class ProjectError(ConfigError):
    """Raised when a project operation is invalid (bad path, duplicate, ...)."""


@dataclass(frozen=True)
class ProjectStatus:
    """Point-in-time health of a registered project."""

    project: ProjectConfig
    path_exists: bool
    is_repository: bool
    inactivity_minutes: int
    auto_push: bool

    @property
    def healthy(self) -> bool:
        return self.path_exists and self.is_repository

    @property
    def state(self) -> str:
        if not self.path_exists:
            return "missing"
        if not self.is_repository:
            return "not a git repository"
        return "enabled" if self.project.enabled else "disabled"


class ProjectManager:
    """CRUD operations over the projects stored in the YAML config."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path

    # -- queries ---------------------------------------------------------
    def load(self) -> AppConfig:
        return load_config(self.config_path)

    def list_projects(self) -> list[ProjectConfig]:
        return list(self.load().projects)

    def get(self, name: str) -> ProjectConfig:
        return self._find(self.load(), name)

    def statuses(self) -> list[ProjectStatus]:
        """Inspect every registered project (path and repository validity)."""
        config = self.load()
        return [self._inspect(config, p) for p in config.projects]

    def status(self, name: str) -> ProjectStatus:
        config = self.load()
        return self._inspect(config, self._find(config, name))

    # -- mutations -------------------------------------------------------
    def add(self, path: Path, name: str | None = None) -> ProjectConfig:
        """Register the repository containing ``path``.

        The stored path is always the repository root, resolved and absolute.
        """
        resolved = path.expanduser().resolve()
        if not resolved.exists():
            raise ProjectError(f"path does not exist: {resolved}")
        if not resolved.is_dir():
            raise ProjectError(f"path is not a directory: {resolved}")

        root = find_repository_root(resolved)
        if root is None:
            raise ProjectError(f"not a Git repository: {resolved}")

        config = self.load()
        for existing in config.projects:
            if existing.path == root:
                raise ProjectError(
                    f"repository already registered as {existing.name!r}: {root}"
                )

        project_name = (name or root.name).strip()
        if not project_name:
            raise ProjectError("project name must not be blank")
        if any(p.name.casefold() == project_name.casefold() for p in config.projects):
            raise ProjectError(
                f"a project named {project_name!r} already exists; "
                "choose another with --name"
            )

        project = ProjectConfig(name=project_name, path=root)
        config.projects.append(project)
        save_config(config, self.config_path)
        return project

    def remove(self, name: str) -> ProjectConfig:
        """Unregister a project. Never touches the repository itself."""
        config = self.load()
        project = self._find(config, name)
        config.projects = [p for p in config.projects if p is not project]
        save_config(config, self.config_path)
        return project

    def set_enabled(self, name: str, enabled: bool) -> ProjectConfig:
        config = self.load()
        project = self._find(config, name)
        project.enabled = enabled
        save_config(config, self.config_path)
        return project

    # -- internals -------------------------------------------------------
    @staticmethod
    def _find(config: AppConfig, name: str) -> ProjectConfig:
        wanted = name.strip().casefold()
        for project in config.projects:
            if project.name.casefold() == wanted:
                return project
        raise ProjectError(f"unknown project: {name!r}")

    @staticmethod
    def _inspect(config: AppConfig, project: ProjectConfig) -> ProjectStatus:
        exists = project.path.is_dir()
        is_repo = exists and find_repository_root(project.path) is not None
        return ProjectStatus(
            project=project,
            path_exists=exists,
            is_repository=is_repo,
            inactivity_minutes=config.effective_inactivity_minutes(project),
            auto_push=config.effective_auto_push(project),
        )
