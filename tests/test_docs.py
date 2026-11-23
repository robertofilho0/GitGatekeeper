"""The shipped docs and deployment files must match the code."""

from __future__ import annotations

import configparser
import re
from pathlib import Path

import pytest
import typer.main

from gitgatekeeper.cli.main import app
from gitgatekeeper.config import load_config

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "deploy" / "systemd" / "gitgatekeeper.service"
README = ROOT / "README.md"


def unit() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read(UNIT, encoding="utf-8")
    return parser


def test_example_config_is_valid() -> None:
    config = load_config(ROOT / "config" / "projects.example.yaml")
    assert config.auto_push is False  # safe default in the example
    assert [p.name for p in config.projects] == ["my-project", "notes"]
    assert config.effective_inactivity_minutes(config.projects[1]) == 30
    assert config.effective_auto_push(config.projects[0]) is False


def test_unit_has_the_expected_sections() -> None:
    parser = unit()
    assert {"Unit", "Service", "Install"} <= set(parser.sections())
    assert parser["Install"]["WantedBy"] == "default.target"


def test_unit_runs_start_in_the_foreground_with_an_explicit_config() -> None:
    exec_start = unit()["Service"]["ExecStart"]
    assert " start " in f"{exec_start} "
    assert "--config " in exec_start
    assert exec_start.startswith("%h/")  # a user path, never a system one
    assert "--daemon" not in exec_start


def test_unit_is_a_user_unit_without_privilege_escalation() -> None:
    service = unit()["Service"]
    assert service["Type"] == "simple"
    assert service["NoNewPrivileges"] == "true"
    forbidden = ("User=", "sudo", "AmbientCapabilities", "CapabilityBoundingSet")
    text = UNIT.read_text(encoding="utf-8")
    assert not any(word in text for word in forbidden)


def test_unit_lets_gitgatekeeper_finish_its_cycle_before_systemd_kills_it() -> None:
    service = unit()["Service"]
    assert int(service["TimeoutStopSec"]) >= 30
    assert "KillSignal" not in service  # default SIGTERM
    assert service["Restart"] == "on-failure"


def test_unit_ssh_agent_lines_are_commented_out() -> None:
    lines = UNIT.read_text(encoding="utf-8").splitlines()
    assert any(x.startswith("#Environment=SSH_AUTH_SOCK=") for x in lines)
    assert not any(x.startswith("Environment=SSH_AUTH_SOCK") for x in lines)


def _command_names() -> list[str]:
    group = typer.main.get_command(app)
    return sorted(group.commands)  # type: ignore[attr-defined]


def test_readme_documents_every_cli_command() -> None:
    text = README.read_text(encoding="utf-8")
    missing = [c for c in _command_names() if f"gitgatekeeper {c}" not in text]
    assert missing == []


def test_readme_does_not_document_commands_that_do_not_exist() -> None:
    text = README.read_text(encoding="utf-8")
    known = set(_command_names())
    for name in re.findall(r"`gitgatekeeper ([a-z]+)", text):
        assert name in known, name


def test_readme_has_the_required_sections() -> None:
    headings = {
        h.strip().lower()
        for h in re.findall(r"^## (.+)$", README.read_text(encoding="utf-8"), re.M)
    }
    for required in (
        "architecture",
        "installation",
        "configuration",
        "security model",
        "tests",
        "running on ubuntu",
        "roadmap",
        "contributing",
        "license",
    ):
        assert required in headings, required


def test_readme_links_point_to_files_that_exist() -> None:
    text = README.read_text(encoding="utf-8")
    for target in re.findall(r"\]\((?!https?:|#)([^)]+)\)", text):
        assert (ROOT / target).exists(), target


@pytest.mark.parametrize(
    "promise",
    [
        "git reset --hard",
        "git clean",
        "git push --force",
        "auto_push: false",
        "never changes your Git or SSH authentication",
    ],
)
def test_readme_states_the_core_safety_promises(promise: str) -> None:
    assert promise.lower() in README.read_text(encoding="utf-8").lower()


def test_readme_is_in_english() -> None:
    text = README.read_text(encoding="utf-8")
    for portuguese in (" não ", " você ", " projeto ", " arquivo "):
        assert portuguese not in text


def test_license_is_present() -> None:
    assert "MIT License" in (ROOT / "LICENSE").read_text(encoding="utf-8")


def test_readme_promises_local_only_and_names_no_external_service() -> None:
    text = README.read_text(encoding="utf-8").lower()
    assert "no network requests of its own" in text
    assert "no telemetry" in text
    for service in ("openai", "anthropic", "api key", "chatgpt"):
        assert service not in text
