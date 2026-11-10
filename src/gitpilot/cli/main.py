"""GitPilot command-line interface."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from gitpilot import __version__
from gitpilot.config import ConfigError, default_config_path
from gitpilot.core import ProjectManager
from gitpilot.git import GitError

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


def _manager(config: Path | None) -> ProjectManager:
    path = config.expanduser().resolve() if config else default_config_path()
    return ProjectManager(path)


def _fail(message: str) -> NoReturn:
    err_console.print(f"[bold red]Error:[/bold red] {escape(message)}")
    raise typer.Exit(code=1)


@app.command()
def version() -> None:
    """Display GitPilot version."""
    console.print(f"[bold green]GitPilot[/bold green] v{__version__}")


@app.command()
def status() -> None:
    """Display agent status."""
    console.print("[yellow]GitPilot is not monitoring projects yet.[/yellow]")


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
) -> None:
    """Register a Git repository for monitoring."""
    try:
        project = _manager(config).add(path, name=name)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    console.print(
        f"Added [bold]{escape(project.name)}[/bold] → {escape(str(project.path))}"
    )


@app.command()
def remove(
    name: Annotated[str, typer.Argument(help="Project name.")],
    config: ConfigOption = None,
) -> None:
    """Unregister a project (the repository itself is never touched)."""
    try:
        project = _manager(config).remove(name)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    console.print(f"Removed [bold]{escape(project.name)}[/bold] from GitPilot.")


@app.command()
def enable(
    name: Annotated[str, typer.Argument(help="Project name.")],
    config: ConfigOption = None,
) -> None:
    """Enable monitoring for a project."""
    try:
        project = _manager(config).set_enabled(name, True)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    console.print(f"Enabled [bold]{escape(project.name)}[/bold].")


@app.command()
def disable(
    name: Annotated[str, typer.Argument(help="Project name.")],
    config: ConfigOption = None,
) -> None:
    """Disable monitoring for a project."""
    try:
        project = _manager(config).set_enabled(name, False)
    except (ConfigError, GitError) as exc:
        _fail(str(exc))
    console.print(f"Disabled [bold]{escape(project.name)}[/bold].")


if __name__ == "__main__":
    app()
