"""Copy settings and history from the old name (GitPilot) to GitGatekeeper.

The program used to be called ``gitpilot``. Its files lived under that name, so
a new install would start empty. Everything here only *copies*: the old files
are never changed or deleted, and nothing already present under the new name is
overwritten.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

LEGACY_NAME = "gitpilot"
LEGACY_DB = "gitpilot.db"
LEGACY_PID = "gitpilot.pid"
NEW_DB = "gitgatekeeper.db"


class MigrationError(Exception):
    """Raised when the old installation cannot be copied safely."""


@dataclass(frozen=True)
class LegacyPaths:
    config: Path
    state_dir: Path
    unit: Path


@dataclass(frozen=True)
class Step:
    done: bool
    message: str


def legacy_paths(
    env: dict[str, str] | None = None, home: Path | None = None
) -> LegacyPaths:
    """Where the old installation kept its files."""
    environ = os.environ if env is None else env
    base = home if home is not None else Path.home()
    override = environ.get("GITPILOT_STATE_DIR")
    if override:
        state = Path(override).expanduser()
    else:
        xdg = environ.get("XDG_STATE_HOME")
        state = (Path(xdg) if xdg else base / ".local" / "state") / LEGACY_NAME
    config_root = environ.get("XDG_CONFIG_HOME")
    unit_root = Path(config_root) if config_root else base / ".config"
    return LegacyPaths(
        config=base / ".config" / LEGACY_NAME / "projects.yaml",
        state_dir=state,
        unit=unit_root / "systemd" / "user" / f"{LEGACY_NAME}.service",
    )


def _old_instance_running(state_dir: Path) -> int | None:
    pid_file = state_dir / LEGACY_PID
    try:
        pid = int(pid_file.read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return pid
    return pid


def migrate(legacy: LegacyPaths, new_config: Path, new_state_dir: Path) -> list[Step]:
    """Copy config and history. Returns what was done and what was skipped."""
    pid = _old_instance_running(legacy.state_dir)
    if pid is not None:
        raise MigrationError(
            f"the old GitPilot is still running (pid {pid}); stop it first with "
            "`gitpilot stop`, or `systemctl --user disable --now gitpilot` if it "
            "runs as a service"
        )
    steps: list[Step] = []
    steps.append(_copy_config(legacy.config, new_config))
    steps.append(_copy_history(legacy.state_dir / LEGACY_DB, new_state_dir / NEW_DB))
    if legacy.unit.exists():
        steps.append(
            Step(
                False,
                f"old systemd unit found at {legacy.unit}; remove it with "
                "`systemctl --user disable --now gitpilot && rm "
                f"{legacy.unit} && systemctl --user daemon-reload`, then run "
                "`gitgatekeeper service install`",
            )
        )
    return steps


def _copy_config(source: Path, target: Path) -> Step:
    if not source.is_file():
        return Step(False, f"no old configuration at {source}")
    if target.exists():
        return Step(False, f"configuration already exists at {target}; left alone")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    except OSError as exc:
        raise MigrationError(f"cannot copy {source} to {target}: {exc}") from exc
    return Step(True, f"configuration copied to {target}")


def _copy_history(source: Path, target: Path) -> Step:
    if not source.is_file():
        return Step(False, f"no old history at {source}")
    if target.exists():
        return Step(False, f"history already exists at {target}; left alone")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # The backup API copies a consistent snapshot even with a -wal file.
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(target)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    except (OSError, sqlite3.Error) as exc:
        target.unlink(missing_ok=True)
        raise MigrationError(f"cannot copy history {source}: {exc}") from exc
    return Step(True, f"history copied to {target}")
