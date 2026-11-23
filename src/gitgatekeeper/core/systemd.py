"""Install GitGatekeeper as a systemd *user* service.

Only files under the user's own config directory are written, and only the
user's own ``systemctl --user`` is called. Nothing system-wide is touched, and
``loginctl enable-linger`` is never run.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

UNIT_NAME = "gitgatekeeper.service"
Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]

# Sockets of the SSH agents desktops use, relative to $XDG_RUNTIME_DIR.
_SSH_SOCKETS = ("gcr/ssh", "keyring/ssh", "ssh-agent.socket")


class SystemdError(Exception):
    """Raised when the service cannot be installed, removed or queried."""


@dataclass(frozen=True)
class UnitStatus:
    installed: bool
    enabled: str
    active: str
    path: Path


def unit_dir(env: dict[str, str] | None = None) -> Path:
    environ = os.environ if env is None else env
    base = environ.get("XDG_CONFIG_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / "systemd" / "user"


def unit_path(env: dict[str, str] | None = None) -> Path:
    return unit_dir(env) / UNIT_NAME


def find_executable() -> Path:
    """Absolute path of the ``gitgatekeeper`` command that is running now."""
    candidates = [Path(sys.argv[0]), Path(sys.executable).parent / "gitgatekeeper"]
    found = shutil.which("gitgatekeeper")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        if candidate.name == "gitgatekeeper" and candidate.is_file():
            return candidate.absolute()
    raise SystemdError(
        "cannot find the gitgatekeeper executable; run this from the environment "
        "where GitGatekeeper is installed"
    )


def quote(value: str) -> str:
    """Quote one ExecStart argument following systemd.syntax rules."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("$", "$$")
    )
    return f'"{escaped}"'


def ssh_socket(runtime_dir: Path | None = None) -> Path | None:
    """The desktop's SSH agent socket, if one is there."""
    if runtime_dir is None:
        value = os.environ.get("XDG_RUNTIME_DIR")
        if not value:
            return None
        runtime_dir = Path(value)
    for relative in _SSH_SOCKETS:
        candidate = runtime_dir / relative
        if candidate.is_socket():
            return candidate
    return None


def render_unit(
    executable: Path,
    config: Path,
    *,
    state_dir: Path | None = None,
    ssh_auth_sock: Path | None = None,
) -> str:
    """Text of the unit file. All paths must be absolute."""
    for path in (executable, config, *([state_dir] if state_dir else [])):
        if not path.is_absolute():
            raise SystemdError(f"path must be absolute: {path}")
    args = [str(executable), "start", "--config", str(config)]
    if state_dir is not None:
        args += ["--state-dir", str(state_dir)]
    exec_start = " ".join(quote(arg) for arg in args)
    lines = [
        "# Written by `gitgatekeeper service install`. Remove it with",
        "# `gitgatekeeper service uninstall`.",
        "[Unit]",
        "Description=GitGatekeeper - Git automation agent",
        "Documentation=https://github.com/robertofilho0/GitGatekeeper",
        "After=default.target",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        "RestartSec=10",
        "# GitGatekeeper finishes the cycle in progress on SIGTERM.",
        "TimeoutStopSec=60",
        "Environment=PYTHONUNBUFFERED=1",
    ]
    if ssh_auth_sock is not None:
        lines.append(f"Environment={quote(f'SSH_AUTH_SOCK={ssh_auth_sock}')}")
    lines += [
        "NoNewPrivileges=true",
        "RestrictSUIDSGID=true",
        "LockPersonality=true",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SystemdError("systemctl not found: systemd is not available") from exc
    except subprocess.TimeoutExpired as exc:
        raise SystemdError(f"{' '.join(command)} timed out") from exc


def _systemctl(run: Runner, *args: str) -> subprocess.CompletedProcess[str]:
    return run(["systemctl", "--user", *args])


def _require_user_manager(run: Runner) -> None:
    result = _systemctl(run, "show-environment")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise SystemdError(
            "systemd user manager is not reachable"
            + (f": {detail}" if detail else "")
            + ". Log in through a normal desktop or SSH session and try again."
        )


def install(
    unit_text: str,
    *,
    path: Path | None = None,
    start: bool = True,
    force: bool = False,
    run: Runner | None = None,
) -> Path:
    """Write the unit, then enable it (and start it unless ``start`` is false)."""
    target = path or unit_path()
    run = run or _run
    _require_user_manager(run)
    if target.exists() and not force:
        if target.read_text(encoding="utf-8", errors="replace") != unit_text:
            raise SystemdError(
                f"{target} already exists and differs; use --force to replace it"
            )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(unit_text, encoding="utf-8")
    except OSError as exc:
        raise SystemdError(f"cannot write {target}: {exc}") from exc
    _check(_systemctl(run, "daemon-reload"), "daemon-reload")
    verb = ("enable", "--now") if start else ("enable",)
    _check(_systemctl(run, *verb, UNIT_NAME), f"enable {UNIT_NAME}")
    return target


def uninstall(*, path: Path | None = None, run: Runner | None = None) -> bool:
    """Stop, disable and delete the unit. Returns False if it was not installed."""
    target = path or unit_path()
    if not target.exists():
        return False
    run = run or _run
    _require_user_manager(run)
    # A unit that is already stopped or disabled is not an error here.
    _systemctl(run, "disable", "--now", UNIT_NAME)
    try:
        target.unlink()
    except OSError as exc:
        raise SystemdError(f"cannot remove {target}: {exc}") from exc
    _check(_systemctl(run, "daemon-reload"), "daemon-reload")
    return True


def unit_status(*, path: Path | None = None, run: Runner | None = None) -> UnitStatus:
    target = path or unit_path()
    if not target.exists():
        return UnitStatus(False, "-", "-", target)
    run = run or _run
    _require_user_manager(run)
    enabled = _systemctl(run, "is-enabled", UNIT_NAME).stdout.strip() or "unknown"
    active = _systemctl(run, "is-active", UNIT_NAME).stdout.strip() or "unknown"
    return UnitStatus(True, enabled, active, target)


def _check(result: subprocess.CompletedProcess[str], what: str) -> None:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise SystemdError(f"systemctl --user {what} failed: {detail}")
