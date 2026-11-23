"""Shared fixtures. Every repository lives under pytest's tmp_path."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

RepoFactory = Callable[[str], Path]


def run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _hermetic_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's global/system Git config out of every test."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Never touch the developer's real GitGatekeeper state (db, logs, pid file)."""
    monkeypatch.setenv("GITGATEKEEPER_STATE_DIR", str(tmp_path / "default-state"))


@pytest.fixture
def make_repo(tmp_path: Path) -> RepoFactory:
    """Create an isolated, empty Git repository and return its path."""

    def _make(name: str) -> Path:
        repo = tmp_path / "repos" / name
        repo.mkdir(parents=True)
        run_git(repo, "init", "-q")
        return repo.resolve()

    return _make


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "cfg" / "projects.yaml"
