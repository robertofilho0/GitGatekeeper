"""start / stop / status / history / logs through the CLI."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gitgatekeeper.cli import main as cli
from gitgatekeeper.cli.main import app
from gitgatekeeper.config import AppConfig, ProjectConfig, save_config
from gitgatekeeper.core import InstanceLock
from gitgatekeeper.core.service import GitGatekeeperService, history_path, status_path
from gitgatekeeper.logging_setup import log_file_path, reset_logging
from gitgatekeeper.storage import HistoryStore

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write

runner = CliRunner()


@pytest.fixture(autouse=True)
def _wide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.console, "width", 220)
    yield  # type: ignore[misc]
    reset_logging()


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    r = make_repo("proj")
    git(r, "symbolic-ref", "HEAD", "refs/heads/main")
    git(r, "config", "user.name", "Dev")
    git(r, "config", "user.email", "dev@example.com")
    write(r, "a.txt", "a\n")
    commit_all(r, "base")
    return r


@pytest.fixture
def sopts(state: Path) -> list[str]:
    """Options for commands that take no --config."""
    return ["--state-dir", str(state)]


@pytest.fixture
def opts(config_path: Path, state: Path) -> list[str]:
    return ["--config", str(config_path), "--state-dir", str(state)]


def register(config_path: Path, repo: Path, **kw: object) -> None:
    save_config(
        AppConfig(projects=[ProjectConfig(name=repo.name, path=repo, **kw)]),  # type: ignore[arg-type]
        config_path,
    )


def store(state: Path) -> HistoryStore:
    return HistoryStore.open(history_path(state))


def seed_commit(state: Path, repo: Path, *, pushed: bool = False) -> str:
    from gitgatekeeper.core import CommitEngine
    from gitgatekeeper.storage import HistoryRecorder

    write(repo, "feature.py", "x = 1\n")
    st = store(state)
    rec = HistoryRecorder(st)
    result = CommitEngine(lock_dir=state / "locks", is_duplicate=rec.is_duplicate).run(
        repo
    )
    rec.record_commit(repo.name, result)
    assert result.commit
    if pushed:
        st.mark_pushed(repo, [result.commit], remote="origin", ref="refs/heads/main")
    return result.commit


# -- status --------------------------------------------------------------------


def test_status_when_not_running(
    opts: list[str], config_path: Path, repo: Path
) -> None:
    register(config_path, repo)
    out = runner.invoke(app, ["status", *opts]).output
    assert "not running" in out
    assert "proj" in out


def test_status_does_not_modify_the_repository(
    opts: list[str], config_path: Path, repo: Path
) -> None:
    register(config_path, repo)
    write(repo, "dirty.txt", "d\n")
    before = git(repo, "status", "--porcelain=v2").stdout
    runner.invoke(app, ["status", *opts])
    assert git(repo, "status", "--porcelain=v2").stdout == before
    assert git(repo, "diff", "--cached", "--name-only").stdout == ""


def test_status_counts_pending_files(
    opts: list[str], config_path: Path, repo: Path
) -> None:
    register(config_path, repo)
    write(repo, "one.txt", "1\n")
    write(repo, "two.txt", "2\n")
    result = runner.invoke(app, ["status", *opts])
    assert result.exit_code == 0
    line = next(x for x in result.output.splitlines() if "proj" in x)
    assert " 2 " in line


def test_status_shows_last_commit_and_disabled_projects(
    opts: list[str], config_path: Path, repo: Path, state: Path
) -> None:
    register(config_path, repo)
    seed_commit(state, repo)
    out = runner.invoke(app, ["status", *opts]).output
    assert "feat" in out
    register(config_path, repo, enabled=False)
    assert "disabled" in runner.invoke(app, ["status", *opts]).output


def test_status_reports_a_missing_repository_without_crashing(
    opts: list[str], config_path: Path, repo: Path, tmp_path: Path
) -> None:
    ghost = tmp_path / "ghost"
    ghost.mkdir()
    save_config(
        AppConfig(projects=[ProjectConfig(name="ghost", path=ghost)]), config_path
    )
    result = runner.invoke(app, ["status", *opts])
    assert result.exit_code == 0
    assert "unavailable" in result.output


def test_status_with_a_running_service_shows_live_data(
    opts: list[str], config_path: Path, repo: Path, state: Path
) -> None:
    register(config_path, repo)
    state.mkdir()
    status_path(state).write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": "2026-01-01T10:00:00+00:00",
                "projects": [
                    {
                        "name": "proj",
                        "watching": True,
                        "error": None,
                        "state": "pending",
                        "idle_seconds": 125.0,
                        "remaining_seconds": 475.0,
                    }
                ],
            }
        )
    )
    with InstanceLock(state):
        out = runner.invoke(app, ["status", *opts]).output
    assert "is running" in out
    assert "pending" in out
    assert "2m05s" in out
    assert "7m55s" in out


def test_status_ignores_a_stale_status_file(
    opts: list[str], config_path: Path, repo: Path, state: Path
) -> None:
    register(config_path, repo)
    state.mkdir()
    status_path(state).write_text(json.dumps({"projects": [{"name": "proj"}]}))
    out = runner.invoke(app, ["status", *opts]).output
    assert "not running" in out


def test_status_survives_a_corrupt_status_file(
    opts: list[str], config_path: Path, repo: Path, state: Path
) -> None:
    register(config_path, repo)
    state.mkdir()
    status_path(state).write_text("{not json")
    with InstanceLock(state):
        result = runner.invoke(app, ["status", *opts])
    assert result.exit_code == 0


def test_status_with_bad_config_fails_cleanly(
    opts: list[str], config_path: Path
) -> None:
    config_path.parent.mkdir(parents=True)
    config_path.write_text("projects: [")
    result = runner.invoke(app, ["status", *opts])
    assert result.exit_code == 1


# -- history / logs ------------------------------------------------------------


def test_history_empty(sopts: list[str]) -> None:
    result = runner.invoke(app, ["history", *sopts])
    assert result.exit_code == 0
    assert "No commits recorded" in result.output


def test_history_lists_commits_with_push_state(
    sopts: list[str], repo: Path, state: Path
) -> None:
    oid = seed_commit(state, repo, pushed=True)
    out = runner.invoke(app, ["history", *sopts]).output
    assert oid[:8] in out
    assert "✓" in out
    assert "feature.py" not in out
    assert "feature.py" in runner.invoke(app, ["history", "--files", *sopts]).output


def test_history_filters_by_project(sopts: list[str], repo: Path, state: Path) -> None:
    seed_commit(state, repo)
    assert "No commits" in runner.invoke(app, ["history", "-p", "other", *sopts]).output
    assert "proj" in runner.invoke(app, ["history", "-p", "proj", *sopts]).output


def test_history_does_not_create_the_database(sopts: list[str], state: Path) -> None:
    runner.invoke(app, ["history", *sopts])
    runner.invoke(app, ["logs", *sopts])
    assert not history_path(state).exists()


def test_history_rejects_a_bad_limit(sopts: list[str]) -> None:
    assert runner.invoke(app, ["history", "--limit", "0", *sopts]).exit_code != 0


def test_logs_shows_events_and_filters(
    sopts: list[str], repo: Path, state: Path
) -> None:
    seed_commit(state, repo)
    out = runner.invoke(app, ["logs", *sopts]).output
    assert "committed" in out
    assert "No events" in runner.invoke(app, ["logs", "--kind", "push", *sopts]).output
    assert runner.invoke(app, ["logs", "--kind", "nope", *sopts]).exit_code == 1


def test_logs_raw_tails_the_log_file(sopts: list[str], state: Path) -> None:
    assert "No log file" in runner.invoke(app, ["logs", "--raw", *sopts]).output
    path = log_file_path(state)
    path.parent.mkdir(parents=True)
    path.write_text("".join(f'{{"message": "line {i}"}}\n' for i in range(10)))
    out = runner.invoke(app, ["logs", "--raw", "-n", "2", *sopts]).output
    assert "line 9" in out
    assert "line 8" in out
    assert "line 7" not in out


def test_logs_raw_does_not_interpret_markup(sopts: list[str], state: Path) -> None:
    path = log_file_path(state)
    path.parent.mkdir(parents=True)
    path.write_text('{"message": "[bold]hi[/bold] [red]x"}\n')
    result = runner.invoke(app, ["logs", "--raw", *sopts])
    assert result.exit_code == 0
    assert "[bold]hi[/bold]" in result.output


# -- stop ----------------------------------------------------------------------


def test_stop_when_not_running(sopts: list[str]) -> None:
    result = runner.invoke(app, ["stop", *sopts])
    assert result.exit_code == 0
    assert "not running" in result.output


def test_stop_refuses_to_signal_a_foreign_process(
    sopts: list[str], state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append(pid))
    with InstanceLock(state):  # held by pytest, which is not GitGatekeeper
        result = runner.invoke(app, ["stop", *sopts])
    assert result.exit_code == 1
    assert "refusing" in result.output
    assert sent == []


def test_stop_failure_exit_codes(
    sopts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for outcome, text in [
        (cli.StopOutcome.TIMEOUT, "did not exit"),
        (cli.StopOutcome.NO_PERMISSION, "not allowed"),
    ]:
        monkeypatch.setattr(cli, "_stop_running", lambda *a, _o=outcome, **k: (_o, 77))
        result = runner.invoke(app, ["stop", *sopts])
        assert result.exit_code == 1
        assert text in result.output
    monkeypatch.setattr(
        cli, "_stop_running", lambda *a, **k: (cli.StopOutcome.STOPPED, 77)
    )
    assert runner.invoke(app, ["stop", *sopts]).exit_code == 0


# -- start ---------------------------------------------------------------------


def test_start_without_projects_fails_and_says_why(opts: list[str]) -> None:
    result = runner.invoke(app, ["start", *opts])
    assert result.exit_code == 1
    assert "no enabled projects" in result.output


def test_start_with_all_projects_disabled_fails(
    opts: list[str], config_path: Path, repo: Path
) -> None:
    register(config_path, repo, enabled=False)
    result = runner.invoke(app, ["start", *opts])
    assert result.exit_code == 1


def test_start_rejects_a_bad_log_level(
    opts: list[str], config_path: Path, repo: Path
) -> None:
    register(config_path, repo)
    result = runner.invoke(app, ["start", "--log-level", "loud", *opts])
    assert result.exit_code == 1


def test_start_refuses_when_already_running(
    opts: list[str], config_path: Path, repo: Path, state: Path
) -> None:
    register(config_path, repo)
    with InstanceLock(state):
        result = runner.invoke(app, ["start", *opts])
    assert result.exit_code == 1
    assert "already running" in result.output
    assert "gitgatekeeper stop" in result.output
    assert "running (logs" not in result.output  # no banner before the refusal


def test_start_runs_until_stopped_and_restores_signal_handlers(
    opts: list[str], config_path: Path, repo: Path, state: Path
) -> None:
    register(config_path, repo)
    holder: list[GitGatekeeperService] = []
    real = cli._build_service

    def build(config: Path | None, st: Path) -> GitGatekeeperService:
        service = real(config, st)
        holder.append(service)
        return service

    before = signal.getsignal(signal.SIGTERM)
    before_reload = signal.getsignal(signal.SIGUSR1)
    cli._build_service = build  # type: ignore[assignment]
    try:
        # Never signal on a timer: if `start` has not installed its handler yet,
        # SIGTERM would kill the whole test run. Wait for the handler instead.
        def signal_when_ready() -> None:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if (
                    signal.getsignal(signal.SIGTERM) != before
                    and holder
                    and log_file_path(state).exists()
                    and "GitGatekeeper started" in log_file_path(state).read_text()
                ):
                    os.kill(os.getpid(), signal.SIGTERM)
                    return
                time.sleep(0.05)

        killer = threading.Thread(target=signal_when_ready, daemon=True)
        killer.start()
        result = runner.invoke(app, ["start", *opts])
        killer.join()
    finally:
        cli._build_service = real  # type: ignore[assignment]
    assert result.exit_code == 0, result.output
    assert "stopped" in result.output
    assert signal.getsignal(signal.SIGTERM) == before
    assert signal.getsignal(signal.SIGUSR1) == before_reload
    assert log_file_path(state).exists()
    assert "GitGatekeeper started" in log_file_path(state).read_text()


# -- restart notes -------------------------------------------------------------


def test_config_changes_mention_restart_only_when_running(
    opts: list[str], config_path: Path, repo: Path, state: Path
) -> None:
    register(config_path, repo)
    quiet = runner.invoke(app, ["disable", "proj", *opts]).output
    assert "restart" not in quiet
    with InstanceLock(state):
        loud = runner.invoke(app, ["enable", "proj", *opts]).output
    assert "gitgatekeeper reload" in loud


# -- real process --------------------------------------------------------------


def test_real_process_start_commit_and_stop(
    config_path: Path, repo: Path, state: Path, tmp_path: Path
) -> None:
    """`start` as a real process, then `stop` shuts it down."""
    save_config(
        AppConfig(
            inactivity_minutes=1,
            projects=[ProjectConfig(name="proj", path=repo, inactivity_minutes=1)],
        ),
        config_path,
    )
    env = {**os.environ, "GITGATEKEEPER_STATE_DIR": str(state)}
    base = [sys.executable, "-m", "gitgatekeeper.cli.main"]
    proc = subprocess.Popen(
        [*base, "start", "--config", str(config_path)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not status_path(state).exists():
            time.sleep(0.1)
        assert status_path(state).exists(), "service did not come up"
        stopped = subprocess.run(
            [*base, "stop", "--timeout", "20"],
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        # `python -m gitgatekeeper.cli.main` has "gitgatekeeper" in its arguments.
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        assert proc.wait(timeout=20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        assert proc.stdout is not None
        proc.stdout.close()
    assert not status_path(state).exists()
    assert "GitGatekeeper stopped" in log_file_path(state).read_text()


# -- profile -------------------------------------------------------------------------


def test_profile_shows_what_gitgatekeeper_learned(
    opts: list[str], config_path: Path, repo: Path
) -> None:
    register(config_path, repo, modules={"ui": ["style.css"]})
    cfg_only = ["--config", opts[1]]
    out = runner.invoke(
        app, ["profile", "proj", "-p", "style.css", "-p", "src/Foo.php", *cfg_only]
    ).output
    assert "style.css → ui" in out
    assert "src/Foo.php → foo" in out


def test_profile_without_overrides_explains_inference(
    opts: list[str], config_path: Path, repo: Path
) -> None:
    register(config_path, repo)
    out = runner.invoke(app, ["profile", "proj", "--config", opts[1]]).output
    assert "inferred" in out


def test_profile_unknown_project_fails(opts: list[str], config_path: Path) -> None:
    result = runner.invoke(app, ["profile", "nope", "--config", opts[1]])
    assert result.exit_code == 1


def test_profile_does_not_touch_the_repository(
    opts: list[str], config_path: Path, repo: Path
) -> None:
    register(config_path, repo)
    write(repo, "dirty.txt", "d\n")
    before = git(repo, "status", "--porcelain=v2").stdout
    runner.invoke(app, ["profile", "proj", "--config", opts[1]])
    assert git(repo, "status", "--porcelain=v2").stdout == before


def test_start_error_names_the_config_and_the_one_being_shadowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: Path, repo: Path
) -> None:
    home = tmp_path / "home"
    user_config = home / ".config" / "gitgatekeeper" / "projects.yaml"
    user_config.parent.mkdir(parents=True)
    save_config(
        AppConfig(projects=[ProjectConfig(name="proj", path=repo)]), user_config
    )
    empty = tmp_path / "work" / "empty.yaml"
    empty.parent.mkdir()
    empty.write_text("projects: []\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GITGATEKEEPER_CONFIG", raising=False)
    result = runner.invoke(
        app, ["start", "--state-dir", str(state), "--config", str(empty)]
    )
    output = "".join(result.output.split())  # undo terminal wrapping
    assert result.exit_code == 1
    assert "noenabledprojects" in output
    assert str(empty) in output
    assert str(user_config) in output
    assert "GITGATEKEEPER_CONFIG" in output
