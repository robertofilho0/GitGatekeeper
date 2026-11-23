"""GitGatekeeper is local-only: no network code, no telemetry, no external APIs.

These tests turn the promise in the README into something that fails loudly if
someone breaks it by accident.
"""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "gitgatekeeper"

# Anything able to open a connection or call a web API.
NETWORK_MODULES = {
    "socket", "ssl", "http", "urllib", "urllib3", "requests", "httpx", "aiohttp",
    "ftplib", "smtplib", "poplib", "imaplib", "telnetlib", "xmlrpc", "websockets",
    "websocket", "grpc", "boto3", "openai", "anthropic", "google", "sentry_sdk",
    "posthog", "mixpanel",
}  # fmt: skip

# The only third-party packages GitGatekeeper may depend on at runtime.
ALLOWED_DEPENDENCIES = {"watchdog", "pydantic", "pyyaml", "typer", "rich"}


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split(".")[0])
    return found


def test_source_tree_is_found() -> None:
    assert len(list(SRC.rglob("*.py"))) > 30


@pytest.mark.parametrize(
    "path", sorted(SRC.rglob("*.py")), ids=lambda p: str(p.relative_to(SRC))
)
def test_no_module_imports_network_libraries(path: Path) -> None:
    assert imported_modules(path) & NETWORK_MODULES == set()


def test_runtime_dependencies_are_the_documented_ones() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = {
        dep.split(">")[0].split("=")[0].split("<")[0].split("[")[0].strip().lower()
        for dep in data["project"]["dependencies"]
    }
    assert names <= ALLOWED_DEPENDENCIES


def test_no_dynamic_imports_of_network_modules() -> None:
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for module in ("socket", "urllib", "requests", "http.client"):
            assert f'import_module("{module}' not in text, path
            assert f"__import__('{module}" not in text, path


REMOTE_VERBS = {"push", "fetch", "pull", "clone", "ls-remote"}


def git_verbs(path: Path) -> set[str]:
    """String arguments of every ``run_git([...])`` call in a module."""
    verbs: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        is_run_git = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_git"
            and node.args
            and isinstance(node.args[0], ast.List)
        )
        if is_run_git:
            verbs |= {
                e.value
                for e in node.args[0].elts  # type: ignore[attr-defined]
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            }
    return verbs


# The push engine pushes; `gitgatekeeper check` may ask a remote one read-only question.
REMOTE_MODULES = {"push_engine.py", "doctor.py"}


def test_only_the_push_engine_and_check_talk_to_a_remote() -> None:
    """Git is the only thing that may reach a remote: to push, or to probe."""
    offenders = {
        str(p.relative_to(SRC)): sorted(git_verbs(p) & REMOTE_VERBS)
        for p in SRC.rglob("*.py")
        if p.name not in REMOTE_MODULES and git_verbs(p) & REMOTE_VERBS
    }
    assert offenders == {}


def test_check_only_ever_probes_it_never_pushes_or_fetches() -> None:
    verbs = git_verbs(SRC / "core" / "doctor.py")
    assert verbs & REMOTE_VERBS == {"ls-remote"}


def test_the_push_engine_never_fetches_or_pulls() -> None:
    verbs = git_verbs(SRC / "core" / "push_engine.py")
    assert not verbs & {"fetch", "pull", "clone", "ls-remote"}
