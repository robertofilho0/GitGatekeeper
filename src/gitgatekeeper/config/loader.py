"""Loading, saving and locating the GitGatekeeper YAML configuration."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import yaml
from pydantic import ValidationError

from gitgatekeeper.config.models import AppConfig

CONFIG_ENV_VAR = "GITGATEKEEPER_CONFIG"
LOCAL_CONFIG = Path("config") / "projects.yaml"
USER_CONFIG = Path("~/.config/gitgatekeeper/projects.yaml")


class ConfigError(Exception):
    """Raised when the configuration cannot be read, parsed or validated."""


def default_config_path() -> Path:
    """Resolve the config file location.

    Order: ``$GITGATEKEEPER_CONFIG``, ``./config/projects.yaml``, then
    ``~/.config/gitgatekeeper/projects.yaml``. A ``./config/projects.yaml`` that
    watches nothing (the template of a checkout, say) never hides a real user
    config: it is skipped while the user config exists. A local file that
    cannot be parsed is still chosen, so its error is shown instead of hidden.
    """
    env_value = os.environ.get(CONFIG_ENV_VAR)
    if env_value:
        return Path(env_value).expanduser().resolve()
    user = USER_CONFIG.expanduser()
    local = (Path.cwd() / LOCAL_CONFIG).resolve()
    if local.is_file():
        if user.is_file() and not _watches_something(local):
            return user
        return local
    return user


def _watches_something(path: Path) -> bool:
    try:
        config = load_config(path)
    except ConfigError:
        return True
    return any(project.enabled for project in config.projects)


def load_config(path: Path) -> AppConfig:
    """Load and validate the config at ``path``.

    A missing file yields an empty default configuration; an unreadable,
    malformed or invalid file raises :class:`ConfigError`.
    """
    if not path.exists():
        return AppConfig()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc

    if raw is None:
        return AppConfig()
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top-level value must be a mapping")

    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration in {path}:\n{exc}") from exc


def save_config(config: AppConfig, path: Path) -> None:
    """Atomically write ``config`` to ``path`` (temp file + rename)."""
    data = config.model_dump(mode="json", exclude_none=True)
    for project in data.get("projects", []):
        if not project.get("modules"):
            project.pop("modules", None)  # keep the file free of empty blocks
        if not project.get("secret_scan_allow"):
            project.pop("secret_scan_allow", None)
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise ConfigError(f"cannot write {path}: {exc}") from exc
