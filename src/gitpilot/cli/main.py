"""GitPilot command-line interface."""

from __future__ import annotations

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

from gitpilot import __version__
from gitpilot.config import ConfigError, default_config_path
from gitpilot.config.loader import USER_CONFIG
from gitpilot.core import ProjectManager, default_state_dir
from gitpilot.core.doctor import Level, check_project
from gitpilot.core.instance import (
    AlreadyRunningError,
    SignalOutcome,
    StopOutcome,
    signal_running,
)
from gitpilot.core.instance import running_pid as _running_pid
from gitpilot.core.instance import stop_running as _stop_running
from gitpilot.core.service import (
    GitPilotService,
    ServiceError,
    history_path,
    read_status,
)
from gitpilot.git import GitError, analyze_repository
from gitpilot.intelligence.profile import detect_profile
from gitpilot.logging_setup import configure_logging, log_file_path, read_log_tail
from gitpilot.storage import HistoryStore, StorageError

app = typer.Typer(
    name="gitpilot",
    help="Intelligent Git automation agent.",
    no_args_is_help=True,
)

console = Console()
err_console = Console(stderr=True)

ConfigOption = Annotated[
    Path | None,
    typer.Option(
        "--config",
        "-c",
        help="Path to projects.yaml (default: $GITPILOT_CONFIG, "
        "./config/projects.yaml or ~/.config/gitpilot/projects.yaml).",
    ),
]


StateDirOption = Annotated[
    Path | None,
    typer.Option(
        "--state-dir",
        envvar="GITPILOT_STATE_DIR",
        help="Where GitPilot keeps its database, logs and locks "
        "(default: ~/.local/state/gitpilot).",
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
            "[yellow]GitPilot is running; apply this change with "
            "`gitpilot reload`.[/yellow]"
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
    """Display GitPilot version."""
    console.print(f"[bold green]GitPilot[/bold green] v{__version__}")


@app.command()
def projects(config: ConfigOption = None) -> None:
    """List registered projects and their current situation."""
    manager = _manager(config)
    try:
        statuses = manager.statuses()
    except (ConfigError, GitError) as exc:
        _fail(str(exc))

    if not statuses:
        console.print("No projects registered. Use [bold]gitpilot add <path>[/bold].")
        return

    table = Table(title="GitPilot projects")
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
    console.print(f"Removed [bold]{escape(project.name)}[/bold] from GitPilot.")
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
    """Show how GitPilot sees a project's architecture (read-only)."""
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
        _fail("no projects configured; add one with `gitpilot add <path>`")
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


def _build_service(config: Path | None, state: Path) -> GitPilotService:
    """Separate function so tests can substitute a fast service."""
    manager = _manager(config)
    try:
        loaded = manager.load()
        return GitPilotService(loaded, state_dir=state, config_loader=manager.load)
    except ServiceError as exc:
        message = f"{exc} (config file in use: {manager.config_path})"
        user_config = USER_CONFIG.expanduser()
        if manager.config_path != user_config.resolve() and user_config.is_file():
            message += (
                f". Another config exists at {user_config}; to use it, pass "
                "--config or set GITPILOT_CONFIG."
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
    """Run GitPilot in the foreground until Ctrl+C or `gitpilot stop`.

    To keep it running in the background, use a supervisor such as systemd.
    """
    state = _state(state_dir)
    pid = _running_pid(state)
    if pid is not None:
        _fail(
            "GitPilot is already running"
            + (f" (pid {pid})" if pid else "")
            + ". See it with `gitpilot status`; stop it with `gitpilot stop`."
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
        f"[bold green]GitPilot[/bold green] v{__version__} running "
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
    console.print("GitPilot stopped.")


@app.command()
def stop(
    state_dir: StateDirOption = None,
    timeout: Annotated[
        float, typer.Option("--timeout", min=1, help="Seconds to wait.")
    ] = 30.0,
) -> None:
    """Ask a running GitPilot to stop (SIGTERM; never SIGKILL)."""
    outcome, pid = _stop_running(_state(state_dir), timeout=timeout)
    if outcome is StopOutcome.NOT_RUNNING:
        console.print("GitPilot is not running.")
    elif outcome is StopOutcome.STOPPED:
        console.print(f"Stopped GitPilot (pid {pid}).")
    elif outcome is StopOutcome.TIMEOUT:
        _fail(
            f"pid {pid} did not exit within {timeout:g}s; it may be finishing a "
            "commit or push. Check again with `gitpilot status`."
        )
    elif outcome is StopOutcome.NO_PERMISSION:
        _fail(f"not allowed to signal pid {pid}.")
    else:
        _fail(f"pid {pid} does not look like GitPilot; refusing to signal it.")


@app.command()
def reload(
    state_dir: StateDirOption = None,
    timeout: Annotated[
        float, typer.Option("--timeout", min=1, help="Seconds to wait for the answer.")
    ] = 20.0,
) -> None:
    """Make the running GitPilot re-read its configuration, without a restart.

    If the file is invalid, the running configuration stays in force.
    """
    state = _state(state_dir)
    if _running_pid(state) is None:
        _fail("GitPilot is not running; start it with `gitpilot start`.")
    status = read_status(state)
    if not status or not status.get("reload_supported"):
        _fail(
            "the running GitPilot was started before `reload` existed (or has not "
            "written its status yet). Restart it once with `gitpilot stop` and "
            "`gitpilot start`; after that `gitpilot reload` works."
        )
    before = _reload_seq(status)
    outcome, pid = signal_running(state, signal.SIGUSR1)
    if outcome is SignalOutcome.NOT_RUNNING:
        _fail("GitPilot is not running; start it with `gitpilot start`.")
    if outcome is SignalOutcome.NO_PERMISSION:
        _fail(f"not allowed to signal pid {pid}.")
    if outcome is SignalOutcome.REFUSED:
        _fail(f"pid {pid} does not look like GitPilot; refusing to signal it.")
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
        "Check `gitpilot logs --raw`."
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
    """Show whether GitPilot is running and what each project is doing."""
    state = _state(state_dir)
    pid = _running_pid(state)
    live = read_status(state) if pid is not None else None
    if pid is None:
        console.print("[yellow]GitPilot is not running.[/yellow]")
    else:
        started = live.get("started_at") if live else None
        console.print(
            f"[green]GitPilot is running[/green] (pid {pid or '?'}"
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

    table = Table(title="GitPilot status")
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
            "see `gitpilot pending`.[/yellow]"
        )


@app.command()
def history(
    project: ProjectOption = None,
    limit: LimitOption = 20,
    files: Annotated[bool, typer.Option("--files", help="List changed files.")] = False,
    state_dir: StateDirOption = None,
) -> None:
    """Show the commits GitPilot made."""
    store = _open_store(_state(state_dir))
    commits = store.recent_commits(project, limit) if store else []
    if not commits:
        console.print("No commits recorded yet.")
        return
    table = Table(title="GitPilot commits")
    for column in ("When (UTC)", "Project", "Commit", "Message", "Pushed"):
        table.add_column(column)
    for item in commits:
        message = escape(item.header)
        if files:
            message += "\n" + "\n".join(f"  {escape(f)}" for f in item.files)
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
        _fail("Give one or more ids (see `gitpilot pending`) or use --all.")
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
    """Show the commits GitPilot prepared and is holding for your approval."""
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
        "Commit with [bold]gitpilot approve <id>[/bold] (or --all); "
        "discard with [bold]gitpilot reject <id>[/bold]."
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
    """Commit what GitPilot prepared, if the files are still exactly as proposed."""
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
    table = Table(title="GitPilot events")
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
