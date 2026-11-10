from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from gitpilot import __version__
from gitpilot.cli.main import app

from .conftest import RepoFactory

runner = CliRunner()


@pytest.fixture
def cfg(config_path: Path) -> list[str]:
    return ["--config", str(config_path)]


def test_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_status_does_not_claim_monitoring() -> None:
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert "not monitoring" in result.output


def test_projects_empty(cfg: list[str]) -> None:
    result = runner.invoke(app, ["projects", *cfg])
    assert result.exit_code == 0
    assert "No projects registered" in result.output


def test_full_lifecycle(cfg: list[str], make_repo: RepoFactory) -> None:
    repo = make_repo("Nexus")

    result = runner.invoke(app, ["add", str(repo), *cfg])
    assert result.exit_code == 0, result.output
    assert "Added" in result.output

    result = runner.invoke(app, ["projects", *cfg])
    assert "Nexus" in result.output
    assert "enabled" in result.output

    assert runner.invoke(app, ["disable", "Nexus", *cfg]).exit_code == 0
    assert "disabled" in runner.invoke(app, ["projects", *cfg]).output

    assert runner.invoke(app, ["enable", "Nexus", *cfg]).exit_code == 0
    assert runner.invoke(app, ["remove", "Nexus", *cfg]).exit_code == 0
    assert "No projects registered" in runner.invoke(app, ["projects", *cfg]).output


def test_add_invalid_path_fails(cfg: list[str], tmp_path: Path) -> None:
    result = runner.invoke(app, ["add", str(tmp_path / "ghost"), *cfg])
    assert result.exit_code == 1
    assert "does not exist" in result.output


def test_add_duplicate_fails(cfg: list[str], make_repo: RepoFactory) -> None:
    repo = make_repo("Nexus")
    assert runner.invoke(app, ["add", str(repo), *cfg]).exit_code == 0
    result = runner.invoke(app, ["add", str(repo), *cfg])
    assert result.exit_code == 1
    assert "already registered" in result.output


@pytest.mark.parametrize("command", ["remove", "enable", "disable"])
def test_unknown_project_fails(cfg: list[str], command: str) -> None:
    result = runner.invoke(app, [command, "ghost", *cfg])
    assert result.exit_code == 1
    assert "unknown project" in result.output


def test_invalid_config_reports_error(config_path: Path, cfg: list[str]) -> None:
    config_path.parent.mkdir(parents=True)
    config_path.write_text("projects: [", encoding="utf-8")
    result = runner.invoke(app, ["projects", *cfg])
    assert result.exit_code == 1
    assert "invalid YAML" in result.output


def test_brackets_in_name_do_not_break_rich(
    cfg: list[str], make_repo: RepoFactory
) -> None:
    repo = make_repo("x")
    result = runner.invoke(app, ["add", str(repo), "--name", "[red]evil[/red]", *cfg])
    assert result.exit_code == 0, result.output
    assert "[red]evil[/red]" in result.output
