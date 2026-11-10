"""Pydantic models describing the GitPilot configuration file."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_INACTIVITY_MINUTES = 10


class ProjectConfig(BaseModel):
    """A single monitored Git project."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    path: Path
    enabled: bool = True
    # ``None`` means "use the global value".
    inactivity_minutes: int | None = Field(default=None, ge=1)
    auto_push: bool | None = None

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
    projects: list[ProjectConfig] = Field(default_factory=list)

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
