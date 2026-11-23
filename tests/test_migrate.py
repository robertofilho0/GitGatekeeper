"""Copying settings and history from the old name (GitPilot)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gitgatekeeper.cli import main as cli
from gitgatekeeper.cli.main import app
from gitgatekeeper.core import migrate

runner = CliRunner()


@pytest.fixture(autouse=True)
def _wide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.console, "width", 220)


def _old_install(home: Path) -> migrate.LegacyPaths:
    legacy = migrate.legacy_paths({}, home)
    legacy.config.parent.mkdir(parents=True)
    legacy.config.write_text("auto_push: false\nprojects: []\n")
    legacy.state_dir.mkdir(parents=True)
    with sqlite3.connect(legacy.state_dir / migrate.LEGACY_DB) as db:
        db.execute("CREATE TABLE t (x TEXT)")
        db.execute("INSERT INTO t VALUES ('kept')")
    return legacy


def test_legacy_paths_follow_xdg_and_overrides(tmp_path: Path) -> None:
    plain = migrate.legacy_paths({}, tmp_path)
    assert plain.config == tmp_path / ".config" / "gitpilot" / "projects.yaml"
    assert plain.state_dir == tmp_path / ".local" / "state" / "gitpilot"
    assert plain.unit == tmp_path / ".config/systemd/user/gitpilot.service"
    xdg = migrate.legacy_paths(
        {"XDG_STATE_HOME": "/s", "XDG_CONFIG_HOME": "/c"}, tmp_path
    )
    assert xdg.state_dir == Path("/s/gitpilot")
    assert xdg.unit == Path("/c/systemd/user/gitpilot.service")
    custom = migrate.legacy_paths({"GITPILOT_STATE_DIR": "/mine"}, tmp_path)
    assert custom.state_dir == Path("/mine")


def test_copies_config_and_history_and_keeps_the_old_files(tmp_path: Path) -> None:
    legacy = _old_install(tmp_path / "home")
    new_config = tmp_path / "new" / "projects.yaml"
    new_state = tmp_path / "newstate"
    steps = migrate.migrate(legacy, new_config, new_state)
    assert [s.done for s in steps] == [True, True]
    assert new_config.read_text() == legacy.config.read_text()
    with sqlite3.connect(new_state / migrate.NEW_DB) as db:
        assert db.execute("SELECT x FROM t").fetchall() == [("kept",)]
    # Nothing old is touched.
    assert legacy.config.exists()
    assert (legacy.state_dir / migrate.LEGACY_DB).exists()


def test_never_overwrites_what_exists_under_the_new_name(tmp_path: Path) -> None:
    legacy = _old_install(tmp_path / "home")
    new_config = tmp_path / "new" / "projects.yaml"
    new_state = tmp_path / "newstate"
    new_config.parent.mkdir()
    new_config.write_text("mine\n")
    new_state.mkdir()
    (new_state / migrate.NEW_DB).write_text("mine")
    steps = migrate.migrate(legacy, new_config, new_state)
    assert [s.done for s in steps] == [False, False]
    assert new_config.read_text() == "mine\n"
    assert (new_state / migrate.NEW_DB).read_text() == "mine"


def test_nothing_to_migrate(tmp_path: Path) -> None:
    legacy = migrate.legacy_paths({}, tmp_path / "empty")
    steps = migrate.migrate(legacy, tmp_path / "c.yaml", tmp_path / "s")
    assert [s.done for s in steps] == [False, False]
    assert not (tmp_path / "c.yaml").exists()
    assert not (tmp_path / "s").exists()


def test_refuses_while_the_old_program_runs(tmp_path: Path) -> None:
    legacy = _old_install(tmp_path / "home")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (legacy.state_dir / migrate.LEGACY_PID).write_text(f"{child.pid}\n")
        with pytest.raises(migrate.MigrationError, match="still running"):
            migrate.migrate(legacy, tmp_path / "c.yaml", tmp_path / "s")
        assert not (tmp_path / "c.yaml").exists()
    finally:
        child.kill()
        child.wait()


def test_stale_pid_file_does_not_block(tmp_path: Path) -> None:
    legacy = _old_install(tmp_path / "home")
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    (legacy.state_dir / migrate.LEGACY_PID).write_text(f"{child.pid}\n")
    steps = migrate.migrate(legacy, tmp_path / "c.yaml", tmp_path / "s")
    assert steps[0].done


def test_reports_old_systemd_unit_without_touching_it(tmp_path: Path) -> None:
    legacy = _old_install(tmp_path / "home")
    legacy.unit.parent.mkdir(parents=True)
    legacy.unit.write_text("[Unit]\n")
    steps = migrate.migrate(legacy, tmp_path / "c.yaml", tmp_path / "s")
    last = steps[-1]
    assert last.done is False
    assert "systemctl --user disable --now gitpilot" in last.message
    assert "gitgatekeeper service install" in last.message
    assert legacy.unit.read_text() == "[Unit]\n"


def test_unreadable_history_fails_cleanly(tmp_path: Path) -> None:
    legacy = _old_install(tmp_path / "home")
    (legacy.state_dir / migrate.LEGACY_DB).write_bytes(b"not a database" * 100)
    new_state = tmp_path / "s"
    with pytest.raises(migrate.MigrationError, match="history"):
        migrate.migrate(legacy, tmp_path / "c.yaml", new_state)
    assert not (new_state / migrate.NEW_DB).exists()


def test_cli_migrate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    legacy = _old_install(home)
    monkeypatch.setattr(migrate, "legacy_paths", lambda: legacy)
    cfg = tmp_path / "new" / "projects.yaml"
    state = tmp_path / "newstate"
    result = runner.invoke(
        app, ["migrate", "--config", str(cfg), "--state-dir", str(state)]
    )
    assert result.exit_code == 0, result.output
    assert "configuration copied" in result.output
    assert "history copied" in result.output
    assert "left in place" in result.output
    assert cfg.exists()
    again = runner.invoke(
        app, ["migrate", "--config", str(cfg), "--state-dir", str(state)]
    )
    assert again.exit_code == 0
    assert "already exists" in again.output
    assert "left in place" not in again.output


def test_cli_migrate_refuses_while_old_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = _old_install(tmp_path / "home")
    (legacy.state_dir / migrate.LEGACY_PID).write_text(f"{os.getpid()}\n")
    monkeypatch.setattr(migrate, "legacy_paths", lambda: legacy)
    result = runner.invoke(
        app,
        ["migrate", "--config", str(tmp_path / "c.yaml"), "--state-dir", str(tmp_path)],
    )
    assert result.exit_code == 1
    assert "still running" in result.output


def test_cli_migrate_ignores_a_local_template_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """./config/projects.yaml (the repo's template) must not receive the copy."""
    home = tmp_path / "home"
    legacy = _old_install(home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GITGATEKEEPER_CONFIG", raising=False)
    monkeypatch.setattr(migrate, "legacy_paths", lambda: legacy)
    work = tmp_path / "checkout"
    (work / "config").mkdir(parents=True)
    (work / "config" / "projects.yaml").write_text("projects: []\n")
    monkeypatch.chdir(work)
    result = runner.invoke(app, ["migrate", "--state-dir", str(tmp_path / "st")])
    assert result.exit_code == 0, result.output
    copied = home / ".config" / "gitgatekeeper" / "projects.yaml"
    assert copied.read_text() == legacy.config.read_text()
    assert (work / "config" / "projects.yaml").read_text() == "projects: []\n"
