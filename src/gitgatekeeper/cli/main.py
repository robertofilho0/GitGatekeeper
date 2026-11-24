"""GitGatekeeper command-line interface."""

from __future__ import annotations

import os
import signal
import time
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from gitgatekeeper import __version__
from gitgatekeeper.config import ConfigError, default_config_path
from gitgatekeeper.config.loader import CONFIG_ENV_VAR, USER_CONFIG
from gitgatekeeper.core import ProjectManager, default_state_dir, migrate, systemd
from gitgatekeeper.core.discovery import (
    DEFAULT_DEPTH,
    default_roots,
    discover,
    parse_selection,
)
from gitgatekeeper.core.doctor import Level, check_project
from gitgatekeeper.core.instance import (
    AlreadyRunningError,
    SignalOutcome,
    StopOutcome,
    signal_running,
)
from gitgatekeeper.core.instance import running_pid as _running_pid
from gitgatekeeper.core.instance import stop_running as _stop_running
from gitgatekeeper.core.service import (
    GitGatekeeperService,
    ServiceError,
    history_path,
    read_status,
)
from gitgatekeeper.core.undo import UndoError, undo_commit
from gitgatekeeper.git import GitError, analyze_repository
from gitgatekeeper.intelligence.profile import detect_profile
from gitgatekeeper.logging_setup import configure_logging, log_file_path, read_log_tail
from gitgatekeeper.storage import HistoryStore, StorageError

app = typer.Typer(
    name="gitgatekeeper",
    help="Intelligent Git automation agent.",
    no_args_is_help=True,
)

service_app = typer.Typer(
    help="Run GitGatekeeper in the background as a systemd user service.",
    no_args_is_help=True,
)
app.add_typer(service_app, name="service")

console = Console()
err_console = Console(stderr=True)

ConfigOption = Annotated[
    Path | None,
    typer.Option(
        "--config",
        "-c",
        help="Path to projects.yaml (default: $GITGATEKEEPER_CONFIG, "
        "./config/projects.yaml or ~/.config/gitgatekeeper/projects.yaml).",
    ),
]


StateDirOption = Annotated[
    Path | None,
    typer.Option(
        "--state-dir",
        envvar="GITGATEKEEPER_STATE_DIR",
        help="Where GitGatekeeper keeps its database, logs and locks "
        "(default: ~/.local/state/gitgatekeeper).",
    ),
]
LimitOption = Annotated[
    int, typer.Option("--limit", "-n", min=1, max=1000, help="Rows to show.")
]
ProjectOption = Annotated[
    str | None, typer.Option("--project", "-p", help="Only this project.")
]


def _state(state_dir: Path | None) -> Path:
    return state_dir.expanduser().resolve() if state_dir else default_state_dir()


def _restart_note(state_dir: Path | None) -> None:
    """The service reads the config once, so tell the user when it is running."""
    if _running_pid(_state(state_dir)) is not None:
        console.print(
            "[yellow]GitGatekeeper is running; apply this change with "
            "`gitgatekeeper reload`.[/yellow]"
        )


def _manager(config: Path | None) -> ProjectManager:
    path = config.expanduser().resolve() if config else default_config_path()
    return ProjectManager(path)


def manager_path(config: Path | None) -> Path:
    return _manager(config).config_path


def _fail(message: str) -> NoReturn:
    err_console.print(f"[bold red]Error:[/bold red] {escape(message)}")
    raise typer.Exit(code=1)


@app.command()
def version() -> None:
    """Display GitGatekeeper version."""
    console.print(f"[bold green]GitGatekeeper[/bold green] v{__version__}")


@app.command()
def projects(config: ConfigOption = None) -> None:
    """List registered projects and their current situation."""
    manager = _manager(config)
    try:
        statuses = manager.statuses()
    except (ConfigError, GitError) as exc:
        _fail(str(exc))

    if not statuses:
        console.print(
            "No projects registered. Use [bold]gitgatekeeper add <path>[/bold]."
        )
        return

    table = Table(title="GitGatekeeper projects")
    table.add_column("Name", style="bold")
    table.add_column("State")
    table.add_column("Inactivity (min)", justify="right")
    table.add_column("Auto-push")
    table.add_column("Path", overflow="fold")
    colors = {"enabled": "green", "disabled": "yellow"}
    for item in statuses:
        color = colors.get(item.state, "red")
        table.add_row(
            escape(item.project.name),
            f"[{color}]{item.state}[/{color}]",
            str(item.inactivity_minutes),
            "yes" if item.auto_push else "no",
            escape(str(item.project.path)),
        )
    console.print(table)


@app.command()
def add(
    path: Annotated[Path, typer.Argument(help="Path inside a Git repository.")],
    name: Annotated[
        str | None, typer.Option("--name", "-n", help="Project name.")
    ] = None,
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Register a Git repository for monitoring."""
    try:
        project = _manager(config).add(path, name=name)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    console.print(
        f"Added [bold]{escape(project.name)}[/bold] → {escape(str(project.path))}"
    )
    _restart_note(state_dir)


@app.command()
def remove(
    name: Annotated[str, typer.Argument(help="Project name.")],
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Unregister a project (the repository itself is never touched)."""
    try:
        project = _manager(config).remove(name)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    console.print(f"Removed [bold]{escape(project.name)}[/bold] from GitGatekeeper.")
    _restart_note(state_dir)


@app.command()
def enable(
    name: Annotated[str, typer.Argument(help="Project name.")],
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Enable monitoring for a project."""
    try:
        project = _manager(config).set_enabled(name, True)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    console.print(f"Enabled [bold]{escape(project.name)}[/bold].")
    _restart_note(state_dir)


@app.command()
def disable(
    name: Annotated[str, typer.Argument(help="Project name.")],
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Disable monitoring for a project."""
    try:
        project = _manager(config).set_enabled(name, False)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    console.print(f"Disabled [bold]{escape(project.name)}[/bold].")
    _restart_note(state_dir)


@app.command()
def profile(
    name: Annotated[str, typer.Argument(help="Project name.")],
    path: Annotated[
        list[str] | None,
        typer.Option("--path", "-p", help="Show which module this file belongs to."),
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Show how GitGatekeeper sees a project's architecture (read-only)."""
    try:
        project = _manager(config).get(name)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    detected = detect_profile(project.path, project.modules)
    info = detected.describe()
    console.print(f"[bold]{escape(project.name)}[/bold] → {escape(str(project.path))}")
    console.print(f"Tracked files: {info['tracked_files']}")
    console.print(f"Languages: {escape(', '.join(detected.languages) or '—')}")
    console.print(f"Project kinds: {escape(', '.join(detected.kinds) or '—')}")
    if detected.python_packages:
        console.print(
            f"Python packages: {escape(', '.join(sorted(detected.python_packages)))}"
        )
    if detected.rules:
        table = Table(title="Modules from your configuration")
        table.add_column("Module", style="bold")
        table.add_column("Paths")
        for rule in detected.rules:
            table.add_row(escape(rule.name), escape(", ".join(rule.patterns)))
        console.print(table)
    else:
        console.print(
            "Modules are inferred from the folder and file names "
            "(add a `modules:` block to the project to override)."
        )
    for item in path or []:
        module = detected.module_for(item)
        console.print(f"{escape(item)} → {escape(module) if module else '—'}")


@app.command()
def check(
    name: Annotated[
        str | None, typer.Argument(help="Project to check (default: all).")
    ] = None,
    config: ConfigOption = None,
    offline: Annotated[
        bool,
        typer.Option(
            "--offline", help="Do not contact the remotes (skip the access probe)."
        ),
    ] = False,
) -> None:
    """Check that each project can be committed and published (read-only).

    Unless --offline is given, it asks each remote once (git ls-remote, never
    prompting) whether it is reachable and accepts you.
    """
    try:
        manager = _manager(config)
        loaded = manager.load()
        selected = [manager.get(name)] if name else list(loaded.projects)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    if not selected:
        _fail("no projects configured; add one with `gitgatekeeper add <path>`")
    marks = {
        Level.OK: "[green]ok[/green]",
        Level.WARN: "[yellow]warn[/yellow]",
        Level.FAIL: "[red]FAIL[/red]",
    }
    failed = False
    for project in selected:
        console.print(
            f"[bold]{escape(project.name)}[/bold] → {escape(str(project.path))}"
        )
        for item in check_project(loaded, project, probe_remote=not offline):
            failed = failed or item.level is Level.FAIL
            console.print(f"  {marks[item.level]}  {escape(item.text)}")
            if item.fix:
                console.print(f"        fix: [cyan]{escape(item.fix)}[/cyan]")
    if failed:
        raise typer.Exit(1)


# -- service control ----------------------------------------------------------------


def _build_service(config: Path | None, state: Path) -> GitGatekeeperService:
    """Separate function so tests can substitute a fast service."""
    manager = _manager(config)
    try:
        loaded = manager.load()
        return GitGatekeeperService(loaded, state_dir=state, config_loader=manager.load)
    except ServiceError as exc:
        message = f"{exc} (config file in use: {manager.config_path})"
        user_config = USER_CONFIG.expanduser()
        if manager.config_path != user_config.resolve() and user_config.is_file():
            message += (
                f". Another config exists at {user_config}; to use it, pass "
                "--config or set GITGATEKEEPER_CONFIG."
            )
        _fail(message)
    except ConfigError as exc:
        _fail(str(exc))


@app.command()
def start(
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
    log_level: Annotated[
        str, typer.Option("--log-level", help="DEBUG, INFO, WARNING or ERROR.")
    ] = "INFO",
) -> None:
    """Run GitGatekeeper in the foreground until Ctrl+C or `gitgatekeeper stop`.

    To keep it running in the background, use a supervisor such as systemd.
    """
    state = _state(state_dir)
    pid = _running_pid(state)
    if pid is not None:
        _fail(
            "GitGatekeeper is already running"
            + (f" (pid {pid})" if pid else "")
            + ". See it with `gitgatekeeper status`; stop it with `gitgatekeeper stop`."
        )
    try:
        configure_logging(state, log_level, console=False)
    except (ValueError, OSError) as exc:
        _fail(str(exc))
    service = _build_service(config, state)

    def _handler(signum: int, _frame: object) -> None:
        service.request_stop()

    def _reload_handler(signum: int, _frame: object) -> None:
        service.request_reload()

    previous = {s: signal.signal(s, _handler) for s in (signal.SIGINT, signal.SIGTERM)}
    previous[signal.SIGUSR1] = signal.signal(signal.SIGUSR1, _reload_handler)
    console.print(
        f"[bold green]GitGatekeeper[/bold green] v{__version__} running "
        f"(logs: {escape(str(log_file_path(state)))}). Ctrl+C to stop."
    )
    console.print(f"Config: {escape(str(manager_path(config)))}")
    try:
        service.run()
    except AlreadyRunningError as exc:
        _fail(str(exc))
    except (ServiceError, OSError) as exc:
        _fail(f"could not start: {exc}")
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    console.print("GitGatekeeper stopped.")


@app.command()
def stop(
    state_dir: StateDirOption = None,
    timeout: Annotated[
        float, typer.Option("--timeout", min=1, help="Seconds to wait.")
    ] = 30.0,
) -> None:
    """Ask a running GitGatekeeper to stop (SIGTERM; never SIGKILL)."""
    outcome, pid = _stop_running(_state(state_dir), timeout=timeout)
    if outcome is StopOutcome.NOT_RUNNING:
        console.print("GitGatekeeper is not running.")
    elif outcome is StopOutcome.STOPPED:
        console.print(f"Stopped GitGatekeeper (pid {pid}).")
    elif outcome is StopOutcome.TIMEOUT:
        _fail(
            f"pid {pid} did not exit within {timeout:g}s; it may be finishing a "
            "commit or push. Check again with `gitgatekeeper status`."
        )
    elif outcome is StopOutcome.NO_PERMISSION:
        _fail(f"not allowed to signal pid {pid}.")
    else:
        _fail(f"pid {pid} does not look like GitGatekeeper; refusing to signal it.")


@app.command()
def reload(
    state_dir: StateDirOption = None,
    timeout: Annotated[
        float, typer.Option("--timeout", min=1, help="Seconds to wait for the answer.")
    ] = 20.0,
) -> None:
    """Make the running GitGatekeeper re-read its configuration, without a restart.

    If the file is invalid, the running configuration stays in force.
    """
    state = _state(state_dir)
    if _running_pid(state) is None:
        _fail("GitGatekeeper is not running; start it with `gitgatekeeper start`.")
    status = read_status(state)
    if not status or not status.get("reload_supported"):
        _fail(
            "the running GitGatekeeper was started before `reload` existed (or has not "
            "written its status yet). Restart it once with `gitgatekeeper stop` and "
            "`gitgatekeeper start`; after that `gitgatekeeper reload` works."
        )
    before = _reload_seq(status)
    outcome, pid = signal_running(state, signal.SIGUSR1)
    if outcome is SignalOutcome.NOT_RUNNING:
        _fail("GitGatekeeper is not running; start it with `gitgatekeeper start`.")
    if outcome is SignalOutcome.NO_PERMISSION:
        _fail(f"not allowed to signal pid {pid}.")
    if outcome is SignalOutcome.REFUSED:
        _fail(f"pid {pid} does not look like GitGatekeeper; refusing to signal it.")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.2)
        latest = read_status(state)
        info = latest.get("reload") if latest else None
        if isinstance(info, dict) and _reload_seq(latest) > before:
            detail = escape(str(info.get("detail", "")))
            if info.get("ok"):
                console.print(f"[green]Reloaded[/green]: {detail}")
                return
            err_console.print(f"[red]Not reloaded[/red]: {detail}")
            err_console.print("The running configuration was kept.")
            raise typer.Exit(code=1)
    _fail(
        f"no answer within {timeout:g}s; the service may be busy with a commit. "
        "Check `gitgatekeeper logs --raw`."
    )


def _reload_seq(status: dict[str, object] | None) -> int:
    info = status.get("reload") if status else None
    seq = info.get("seq") if isinstance(info, dict) else 0
    return seq if isinstance(seq, int) else 0


def _fmt_seconds(value: object) -> str:
    if not isinstance(value, int | float):
        return "—"
    seconds = int(value)
    minutes, secs = divmod(seconds, 60)
    return f"{minutes}m{secs:02d}s" if minutes else f"{secs}s"


def _ago(stamp: str | None) -> str:
    if not stamp:
        return "—"
    try:
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    seconds = (datetime.now(UTC) - then).total_seconds()
    return f"{_fmt_seconds(max(seconds, 0))} ago" if seconds < 3600 else stamp[:16]


def _open_store(state: Path) -> HistoryStore | None:
    path = history_path(state)
    if not path.exists():
        return None
    try:
        return HistoryStore.open(path)
    except StorageError as exc:
        _fail(f"history database unavailable: {exc}")


@app.command()
def status(config: ConfigOption = None, state_dir: StateDirOption = None) -> None:
    """Show whether GitGatekeeper is running and what each project is doing."""
    state = _state(state_dir)
    pid = _running_pid(state)
    live = read_status(state) if pid is not None else None
    if pid is None:
        console.print("[yellow]GitGatekeeper is not running.[/yellow]")
    else:
        started = live.get("started_at") if live else None
        console.print(
            f"[green]GitGatekeeper is running[/green] (pid {pid or '?'}"
            f"{', since ' + str(started) if started else ''})."
        )
    try:
        loaded = _manager(config).load()
    except ConfigError as exc:
        _fail(str(exc))

    by_name = {}
    if live and isinstance(live.get("projects"), list):
        by_name = {p.get("name"): p for p in live["projects"] if isinstance(p, dict)}
    store = _open_store(state)

    table = Table(title="GitGatekeeper status")
    for column in (
        "Project",
        "Branch",
        "State",
        "Idle",
        "Next cycle",
        "Pending",
        "Last commit",
    ):
        table.add_column(column)
    table.add_column("Auto-push")
    for project in loaded.projects:
        info = by_name.get(project.name, {})
        if not project.enabled:
            state_text = "[yellow]disabled[/yellow]"
        elif info.get("error"):
            state_text = f"[red]error: {escape(str(info['error']))}[/red]"
        elif info:
            state_text = escape(str(info.get("state", "idle")))
        else:
            state_text = "—" if pid is None else "[yellow]not watched[/yellow]"
        branch = "—"
        try:
            snap = analyze_repository(project.path)
            pending = str(len(snap.files))
            if snap.branch.name:
                patterns = loaded.effective_protected_branches(project)
                locked = any(fnmatchcase(snap.branch.name, p) for p in patterns)
                branch = escape(snap.branch.name)
                if snap.branch.ahead:
                    branch += f" ↑{snap.branch.ahead}"
                if locked:
                    branch += " [yellow](protected)[/yellow]"
        except GitError:
            pending = "[red]unavailable[/red]"
        last = store.last_commit(project.name) if store else None
        table.add_row(
            escape(project.name),
            branch,
            state_text,
            _fmt_seconds(info.get("idle_seconds")),
            _fmt_seconds(info.get("remaining_seconds")),
            pending,
            escape(f"{last.header} ({_ago(last.created_at)})") if last else "—",
            "yes" if loaded.effective_auto_push(project) else "no",
        )
    console.print(table)
    waiting = len(store.pending()) if store else 0
    if waiting:
        console.print(
            f"[yellow]{waiting} commit(s) waiting for approval: "
            "see `gitgatekeeper pending`.[/yellow]"
        )


@app.command()
def history(
    project: ProjectOption = None,
    limit: LimitOption = 20,
    files: Annotated[bool, typer.Option("--files", help="List changed files.")] = False,
    state_dir: StateDirOption = None,
) -> None:
    """Show the commits GitGatekeeper made."""
    store = _open_store(_state(state_dir))
    commits = store.recent_commits(project, limit) if store else []
    if not commits:
        console.print("No commits recorded yet.")
        return
    table = Table(title="GitGatekeeper commits")
    for column in ("When (UTC)", "Project", "Commit", "Message", "Pushed"):
        table.add_column(column)
    for item in commits:
        message = escape(item.header)
        if files:
            message += "\n" + "\n".join(f"  {escape(f)}" for f in item.files)
        if item.undone:
            message = f"[dim strike]{message}[/dim strike] [yellow](undone)[/yellow]"
        table.add_row(
            item.created_at[:19].replace("T", " "),
            escape(item.project),
            item.oid[:8],
            message,
            "[green]✓[/green]" if item.pushed else "—",
        )
    console.print(table)


def _pick_pending(
    store: HistoryStore | None,
    ids: list[int] | None,
    everything: bool,
    project: str | None,
) -> list[int]:
    """The proposals a command applies to, oldest first."""
    if not ids and not everything:
        _fail("Give one or more ids (see `gitgatekeeper pending`) or use --all.")
    if ids and everything:
        _fail("Use either ids or --all, not both.")
    if everything:
        return [p.id for p in store.pending(project)] if store else []
    return sorted(set(ids or []))


@app.command()
def pending(
    project: ProjectOption = None,
    files: Annotated[bool, typer.Option("--files", help="List changed files.")] = False,
    state_dir: StateDirOption = None,
) -> None:
    """Show the commits GitGatekeeper prepared and is holding for your approval."""
    store = _open_store(_state(state_dir))
    held = store.pending(project) if store else []
    if not held:
        console.print("Nothing is waiting for approval.")
        return
    table = Table(title="Waiting for approval")
    for column in ("Id", "Project", "Branch", "Prepared (UTC)", "Message", "Files"):
        table.add_column(column)
    for item in held:
        message = escape(item.header)
        if files:
            message += "\n" + "\n".join(f"  {escape(f)}" for f in item.files)
        table.add_row(
            str(item.id),
            escape(item.project),
            escape(item.branch or "—"),
            item.created_at[:19].replace("T", " "),
            message,
            str(len(item.files)),
        )
    console.print(table)
    console.print(
        "Commit with [bold]gitgatekeeper approve <id>[/bold] (or --all); "
        "discard with [bold]gitgatekeeper reject <id>[/bold]."
    )


@app.command()
def approve(
    ids: Annotated[list[int] | None, typer.Argument(help="Ids to approve.")] = None,
    everything: Annotated[
        bool, typer.Option("--all", help="Approve everything that is waiting.")
    ] = False,
    project: ProjectOption = None,
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Commit what GitGatekeeper prepared, if the files are unchanged."""
    state = _state(state_dir)
    chosen = _pick_pending(_open_store(state), ids, everything, project)
    if not chosen:
        console.print("Nothing is waiting for approval.")
        return
    service = _build_service(config, state)
    failed = False
    for pending_id in chosen:
        try:
            result, push = service.approve(pending_id)
        except ServiceError as exc:
            err_console.print(f"[red]#{pending_id}[/red] {escape(str(exc))}")
            failed = True
            continue
        if result.committed:
            line = f"[green]#{pending_id} committed[/green] {(result.commit or '')[:8]}"
            if result.message:
                line += f" {escape(result.message.header)}"
            if push is not None:
                line += f" (push: {push.outcome.value})"
            console.print(line)
            continue
        failed = True
        err_console.print(
            f"[red]#{pending_id} not committed[/red] "
            f"({result.reason.value if result.reason else result.outcome.value}): "
            f"{escape(result.detail or 'nothing to commit')}"
        )
    if failed:
        raise typer.Exit(code=1)


@app.command()
def reject(
    ids: Annotated[list[int] | None, typer.Argument(help="Ids to discard.")] = None,
    everything: Annotated[
        bool, typer.Option("--all", help="Discard everything that is waiting.")
    ] = False,
    project: ProjectOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Discard prepared commits. Your files are not touched."""
    store = _open_store(_state(state_dir))
    chosen = _pick_pending(store, ids, everything, project)
    if not chosen or store is None:
        console.print("Nothing is waiting for approval.")
        return
    failed = False
    for pending_id in chosen:
        record = store.get_pending(pending_id)
        if record is None or not store.decide_pending(pending_id, "rejected"):
            state = record.status if record else "unknown"
            err_console.print(f"[red]#{pending_id}[/red] not waiting ({state})")
            failed = True
            continue
        console.print(f"#{pending_id} rejected: {escape(record.header)}")
    if failed:
        raise typer.Exit(code=1)


def _free_name(wanted: str, parent: str, taken: set[str]) -> str:
    """``wanted``, or ``parent-wanted`` / ``wanted-2`` if the name is in use."""
    for candidate in (wanted, f"{parent}-{wanted}"):
        if candidate.casefold() not in taken:
            return candidate
    number = 2
    while f"{wanted}-{number}".casefold() in taken:
        number += 1
    return f"{wanted}-{number}"


@app.command()
def init(
    root: Annotated[
        list[Path] | None,
        typer.Option(
            "--root",
            "-r",
            help="Folder to search for repositories (repeatable). Default: the "
            "usual code folders under your home, such as ~/Projects or ~/dev.",
        ),
    ] = None,
    depth: Annotated[
        int, typer.Option("--depth", min=1, max=8, help="How deep to search.")
    ] = DEFAULT_DEPTH,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Register everything found.")
    ] = False,
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Find your repositories and register them (first-time setup).

    Read-only until you confirm: nothing in any repository is changed, and an
    existing configuration is only added to, never overwritten.
    """
    manager = _manager(config)
    try:
        current = manager.load()
    except ConfigError as exc:
        _fail(str(exc))
    roots = list(root) if root else default_roots()
    if not roots:
        _fail(
            "no usual code folder found under your home; "
            "say where to look with --root PATH"
        )
    try:
        found = discover(roots, depth=depth)
    except (OSError, GitError) as exc:
        _fail(str(exc))
    known = {project.path for project in current.projects}
    fresh = [item for item in found if item.path not in known]
    where = ", ".join(escape(str(r)) for r in roots)
    if not fresh:
        console.print(
            f"No new repositories found under {where} "
            f"({len(found) - len(fresh)} already registered)."
        )
        return

    table = Table(title=f"Repositories found under {where}")
    table.add_column("#", justify="right")
    table.add_column("Name", style="bold")
    table.add_column("Branch")
    table.add_column("Remote", overflow="fold")
    table.add_column("Note")
    for number, item in enumerate(fresh, start=1):
        protected = item.branch in current.protected_branches
        notes = []
        if protected:
            notes.append("protected branch: not committed")
        if item.remote is None:
            notes.append("no remote")
        table.add_row(
            str(number),
            escape(item.name),
            escape(item.branch or "(detached)"),
            escape(item.remote or "—"),
            "; ".join(notes) or "—",
        )
    console.print(table)

    if yes:
        chosen = list(range(len(fresh)))
    else:
        while True:
            answer = typer.prompt(
                "Register which ones? (all, none, or e.g. 1,3,5-7)", default="all"
            )
            try:
                chosen = parse_selection(answer, len(fresh))
                break
            except ValueError as exc:
                err_console.print(f"[red]{escape(str(exc))}[/red]")
    if not chosen:
        console.print("Nothing registered.")
        return

    taken = {project.name.casefold() for project in current.projects}
    added = 0
    for index in chosen:
        item = fresh[index]
        name = _free_name(item.name, item.path.parent.name, taken)
        try:
            manager.add(item.path, name=name)
        except (ConfigError, GitError) as exc:
            err_console.print(
                f"[red]Skipped {escape(item.name)}:[/red] {escape(str(exc))}"
            )
            continue
        taken.add(name.casefold())
        added += 1
    console.print(
        f"Registered [bold]{added}[/bold] repositor{'y' if added == 1 else 'ies'} in "
        f"{escape(str(manager.config_path))}."
    )
    console.print(
        "Safe defaults: nothing is pushed (auto_push off) and main/master are never "
        "committed.\nNext: [bold]gitgatekeeper check[/bold], then "
        "[bold]gitgatekeeper service install[/bold] "
        "(or [bold]gitgatekeeper start[/bold])."
    )
    _restart_note(state_dir)


def _unit_error(exc: systemd.SystemdError) -> NoReturn:
    _fail(str(exc))


@app.command("migrate")
def migrate_command(
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Copy your settings and history from the old name (GitPilot).

    Only copies: the old files are never changed or deleted, and nothing that
    already exists under the new name is overwritten.
    """
    # Not default_config_path(): a ./config/projects.yaml in the current folder
    # (this repository's own template, say) must never be taken for the user's
    # settings and made to shadow the copy.
    if config is not None:
        target = config.expanduser().resolve()
    else:
        target = Path(os.environ.get(CONFIG_ENV_VAR) or USER_CONFIG).expanduser()
    try:
        steps = migrate.migrate(migrate.legacy_paths(), target, _state(state_dir))
    except migrate.MigrationError as exc:
        _fail(str(exc))
    for step in steps:
        mark = "[green]✓[/green]" if step.done else "[yellow]•[/yellow]"
        console.print(f"{mark} {escape(step.message)}")
    if any(step.done for step in steps):
        console.print(
            "Old files were left in place; delete them yourself when you are happy."
        )
        console.print("Next: [bold]gitgatekeeper check[/bold].")


@service_app.command("install")
def service_install(
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
    start: Annotated[
        bool, typer.Option("--start/--no-start", help="Start it now.")
    ] = True,
    force: Annotated[
        bool, typer.Option("--force", help="Replace a different existing unit.")
    ] = False,
) -> None:
    """Install and enable GitGatekeeper as a systemd user service."""
    manager = _manager(config)
    try:
        loaded = manager.load()
    except ConfigError as exc:
        _fail(str(exc))
    if not manager.config_path.is_file() or not any(p.enabled for p in loaded.projects):
        _fail(
            f"{manager.config_path} watches no project yet; "
            "run `gitgatekeeper init` (or `gitgatekeeper add <path>`) first"
        )
    state = _state(state_dir)
    try:
        before = systemd.unit_status()
        pid = _running_pid(state)
        if start and pid is not None and before.active != "active":
            _fail(
                "GitGatekeeper is already running in the foreground"
                + (f" (pid {pid})" if pid else "")
                + "; stop it with `gitgatekeeper stop` first, or use --no-start"
            )
        unit = systemd.render_unit(
            systemd.find_executable(),
            manager.config_path,
            state_dir=_state(state_dir) if state_dir is not None else None,
            ssh_auth_sock=systemd.ssh_socket(),
        )
        path = systemd.install(unit, start=start, force=force)
    except systemd.SystemdError as exc:
        _unit_error(exc)
    console.print(f"Installed [bold]{escape(str(path))}[/bold].")
    console.print(
        "Running now. Follow it with `gitgatekeeper status`."
        if start
        else "Enabled; it starts at your next login, or run "
        "`systemctl --user start gitgatekeeper`."
    )
    console.print(
        "It runs while you are logged in. To keep it running after logout, run "
        "`loginctl enable-linger $USER` yourself; GitGatekeeper never does that."
    )


@service_app.command("uninstall")
def service_uninstall() -> None:
    """Stop, disable and remove the systemd user service."""
    try:
        removed = systemd.uninstall()
    except systemd.SystemdError as exc:
        _unit_error(exc)
    if removed:
        console.print("Service stopped, disabled and removed.")
    else:
        console.print("The service is not installed.")


@service_app.command("status")
def service_status() -> None:
    """Show whether the systemd user service is installed and running."""
    try:
        info = systemd.unit_status()
    except systemd.SystemdError as exc:
        _unit_error(exc)
    if not info.installed:
        console.print("Not installed. Use `gitgatekeeper service install`.")
        return
    console.print(
        f"Unit: {escape(str(info.path))}\n"
        f"Enabled: {info.enabled}\nActive: {info.active}"
    )


@app.command()
def undo(
    project: Annotated[str, typer.Argument(help="Project whose last commit to undo.")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask.")] = False,
    config: ConfigOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Take back the last commit GitGatekeeper made in a project.

    Your files are left exactly as they are; only the commit goes away. It is
    refused if the commit was pushed, is not the latest one, or you have staged
    changes. The same set of changes is not committed again automatically.
    """
    try:
        name = _manager(config).get(project).name
    except ConfigError as exc:
        _fail(str(exc))
    state = _state(state_dir)
    store = _open_store(state)
    record = store.last_commit(name) if store else None
    if store is None or record is None:
        _fail(f"GitGatekeeper has no commit to undo in {name!r}")
    if record.pushed:
        _fail(
            f"{record.oid[:8]} was already pushed; GitGatekeeper never rewrites "
            f"published history. Use `git revert {record.oid[:8]}` instead"
        )
    shown = record.files[:8]
    console.print(
        f"[bold]{escape(record.header)}[/bold]\n"
        f"{record.oid[:8]} on {escape(record.branch or '(detached)')}, "
        f"{record.created_at[:19].replace('T', ' ')} UTC, {len(record.files)} file(s)"
    )
    for path in shown:
        console.print(f"  {escape(path)}")
    if len(record.files) > len(shown):
        console.print(f"  ... and {len(record.files) - len(shown)} more")
    if not yes and not typer.confirm(
        "Undo this commit? Your files stay exactly as they are", default=False
    ):
        console.print("Nothing changed.")
        return
    try:
        result = undo_commit(Path(record.repo), record.oid, lock_dir=state / "locks")
    except UndoError as exc:
        _fail(str(exc))
    store.mark_undone(record.id)
    store.add_event(
        project=name,
        kind="commit",
        outcome="undone",
        detail=record.header,
        commit_oid=record.oid,
    )
    console.print(
        f"Undone: {escape(record.header)}. The changes are back in your working "
        "tree, not staged.\n"
        "GitGatekeeper will not commit this exact set of changes again; once you "
        "edit them it commits the new version after the usual inactivity.\n"
        f"To put the commit back: git reset {result.oid[:8]}"
    )


@app.command()
def logs(
    project: ProjectOption = None,
    kind: Annotated[str | None, typer.Option("--kind", help="commit or push.")] = None,
    limit: LimitOption = 30,
    raw: Annotated[
        bool, typer.Option("--raw", help="Tail the JSON log file instead.")
    ] = False,
    state_dir: StateDirOption = None,
) -> None:
    """Show recent cycle events (or, with --raw, the service log file)."""
    state = _state(state_dir)
    if raw:
        lines = read_log_tail(log_file_path(state), limit)
        if not lines:
            console.print("No log file yet.")
        for line in lines:
            console.print(escape(line), soft_wrap=True, highlight=False)
        return
    if kind not in (None, "commit", "push"):
        _fail("--kind must be 'commit' or 'push'")
    store = _open_store(state)
    events = store.recent_events(project, kind=kind, limit=limit) if store else []
    if not events:
        console.print("No events recorded yet.")
        return
    table = Table(title="GitGatekeeper events")
    for column in ("When (UTC)", "Project", "Kind", "Outcome", "Reason", "Detail"):
        table.add_column(column)
    for ev in events:
        table.add_row(
            ev.created_at[:19].replace("T", " "),
            escape(ev.project),
            ev.kind,
            ev.outcome,
            ev.reason or "—",
            escape(ev.detail),
        )
    console.print(table)


if __name__ == "__main__":
    app()
