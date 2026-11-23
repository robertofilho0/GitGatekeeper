"""Reloading the configuration of a running service, and `gitgatekeeper reload`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gitgatekeeper.cli import main as cli
from gitgatekeeper.cli.main import app
from gitgatekeeper.config import AppConfig, ConfigError, ProjectConfig, save_config
from gitgatekeeper.core import InstanceLock
from gitgatekeeper.core.commit_engine import Outcome
from gitgatekeeper.core.instance import SignalOutcome, signal_running
from gitgatekeeper.core.service import GitGatekeeperService, read_status, status_path

from .conftest import RepoFactory
from .diff_helpers import git, write
from .test_service import Running, init_repo, wait_for

runner = CliRunner()
QUIET = 0.6


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    return init_repo(make_repo("proj"))


@pytest.fixture
def other(make_repo: RepoFactory) -> Path:
    return init_repo(make_repo("other"))


def cfg(*projects: ProjectConfig, **options: object) -> AppConfig:
    return AppConfig(projects=list(projects), protected_branches=[], **options)  # type: ignore[arg-type]


def proj(repo: Path, **options: object) -> ProjectConfig:
    return ProjectConfig(name=repo.name, path=repo, **options)  # type: ignore[arg-type]


class Source:
    """A configuration that can change between reloads, like the file does."""

    def __init__(self, config: AppConfig) -> None:
        self.config: AppConfig | Exception = config

    def __call__(self) -> AppConfig:
        if isinstance(self.config, Exception):
            raise self.config
        return self.config


def make(
    state: Path, source: Source, *, fixed: bool = True, **options: object
) -> GitGatekeeperService:
    config = source()
    thresholds = {p.name: QUIET for p in config.projects} if fixed else None
    return GitGatekeeperService(
        config,
        state_dir=state,
        config_loader=source,
        thresholds=thresholds,
        debounce=0.1,
        max_wait=0.5,
        status_interval=0.2,
        **options,  # type: ignore[arg-type]
    )


def last_reload(state: Path) -> dict[str, object] | None:
    status = read_status(state)
    info = status.get("reload") if status else None
    return info if isinstance(info, dict) else None


def watching(state: Path) -> dict[str, bool]:
    status = read_status(state) or {}
    return {p["name"]: p["watching"] for p in status.get("projects", [])}  # type: ignore[union-attr]


# -- the service ---------------------------------------------------------------


def test_a_service_without_a_loader_says_it_cannot_reload(
    repo: Path, state: Path
) -> None:
    service = GitGatekeeperService(cfg(proj(repo)), state_dir=state)
    result = service.reload()
    assert not result.ok
    assert "cannot reload" in result.detail


def test_an_unreadable_file_keeps_the_running_configuration(
    repo: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo)))
    with Running(make(state, source)) as run:
        assert wait_for(lambda: watching(state).get("proj") is True)
        monitor = run.service._monitor
        source.config = ConfigError("projects.yaml: line 3: bad indentation")
        result = run.service.reload()
        assert not result.ok
        assert "bad indentation" in result.detail
        assert run.service._monitor is monitor
        assert watching(state) == {"proj": True}
        info = last_reload(state)
        assert info is not None and info["ok"] is False


def test_a_configuration_with_no_enabled_project_is_refused(
    repo: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo)))
    with Running(make(state, source)) as run:
        assert wait_for(lambda: watching(state).get("proj") is True)
        source.config = cfg(proj(repo, enabled=False))
        result = run.service.reload()
        assert not result.ok
        assert "no project" in result.detail
        assert watching(state) == {"proj": True}


def test_an_unchanged_file_changes_nothing(repo: Path, state: Path) -> None:
    source = Source(cfg(proj(repo)))
    with Running(make(state, source)) as run:
        assert wait_for(lambda: watching(state).get("proj") is True)
        monitor = run.service._monitor
        result = run.service.reload()
        assert result.ok and result.detail == "nothing changed"
        assert run.service._monitor is monitor


def test_changed_settings_apply_without_restarting_the_watchers(
    repo: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo)))
    service = make(state, source)
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        monitor, detector = service._monitor, service._detector
        source.config = cfg(proj(repo), require_approval=True)
        result = service.reload()
        assert result.ok and result.detail == "settings updated"
        assert service._monitor is monitor and service._detector is detector
        write(repo, "feature.py", "x = 1\n")
        assert service.process("proj").commit.outcome is Outcome.HELD


def test_a_new_project_starts_being_watched(
    repo: Path, other: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo)))
    service = make(state, source)
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        source.config = cfg(proj(repo), proj(other))
        result = service.reload()
        assert result.ok and result.added == ("other",)
        assert result.detail == "added: other"
        assert wait_for(lambda: watching(state).get("other") is True)
        write(other, "new.py", "y = 1\n")
        assert wait_for(
            lambda: any(
                p["name"] == "other" and p["state"] != "idle"
                for p in (read_status(state) or {}).get("projects", [])  # type: ignore[union-attr]
            )
        )


def test_a_removed_project_is_no_longer_watched_or_scheduled(
    repo: Path, other: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo), proj(other)))
    service = make(state, source)
    with Running(service):
        assert wait_for(lambda: watching(state) == {"proj": True, "other": True})
        service._retry_due["other"] = (time.monotonic() + 999, 1)
        source.config = cfg(proj(repo), proj(other, enabled=False))
        result = service.reload()
        assert result.ok and result.removed == ("other",)
        assert wait_for(lambda: watching(state) == {"proj": True})
        assert "other" not in service._retry_due
        assert "other" not in service._projects


def test_a_changed_path_restarts_the_watchers(
    repo: Path, other: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo)))
    service = make(state, source)
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        monitor = service._monitor
        source.config = cfg(ProjectConfig(name="proj", path=other))
        result = service.reload()
        assert result.ok and result.changed == ("proj",)
        assert service._monitor is not monitor
        assert wait_for(lambda: watching(state).get("proj") is True)


def test_a_changed_inactivity_window_restarts_the_detector(
    repo: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo)))
    service = make(state, source, fixed=False)
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        detector = service._detector
        source.config = cfg(proj(repo, inactivity_minutes=7))
        assert service.reload().ok
        assert service._detector is not detector
        assert service._thresholds == {"proj": 7 * 60.0}


def test_explicit_windows_stay_and_new_projects_use_the_config(
    repo: Path, other: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo)))
    service = make(state, source)  # fixed: proj has QUIET
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        source.config = cfg(proj(repo), proj(other, inactivity_minutes=3))
        assert service.reload().ok
        assert service._thresholds == {"proj": QUIET, "other": 180.0}


def test_a_failed_restart_rolls_back_to_the_old_configuration(
    repo: Path, other: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo)))
    service = make(state, source)
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        real = service._start
        calls: list[int] = []

        def flaky() -> None:
            calls.append(1)
            if len(calls) == 1:
                raise OSError("inotify limit reached")
            real()

        service._start = flaky  # type: ignore[method-assign]
        old_config = service._config
        source.config = cfg(proj(repo), proj(other))
        result = service.reload()
        assert not result.ok
        assert "inotify limit" in result.detail
        assert service._config is old_config
        assert set(service._projects) == {"proj"}
        assert len(calls) == 2  # the second start restored the old watchers
        assert wait_for(lambda: watching(state) == {"proj": True})


def test_an_unexpected_failure_is_reported_and_the_service_survives(
    repo: Path, state: Path
) -> None:
    source = Source(cfg(proj(repo)))
    service = make(state, source, fixed=False)
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        source.config = cfg(proj(repo), inactivity_minutes=9)  # needs a restart

        def boom() -> None:
            raise RuntimeError("watchers exploded")

        service._stop_watchers = boom  # type: ignore[method-assign]
        result = service.reload()
        assert not result.ok and "watchers exploded" in result.detail
        info = last_reload(state)
        assert info is not None and info["ok"] is False


def test_the_run_loop_reloads_when_asked(repo: Path, other: Path, state: Path) -> None:
    source = Source(cfg(proj(repo)))
    service = make(state, source)
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        assert (read_status(state) or {}).get("reload_supported") is True
        assert last_reload(state) is None
        source.config = cfg(proj(repo), proj(other))
        service.request_reload()
        assert wait_for(lambda: last_reload(state) is not None)
        info = last_reload(state)
        assert info is not None
        assert info["seq"] == 1 and info["ok"] is True
        assert info["detail"] == "added: other"


def test_each_reload_gets_a_new_sequence_number(repo: Path, state: Path) -> None:
    source = Source(cfg(proj(repo)))
    service = make(state, source)
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        service.reload()
        source.config = ConfigError("broken")
        service.reload()
        info = last_reload(state)
        assert info is not None and info["seq"] == 2 and info["ok"] is False


def test_reload_does_not_touch_the_repositories(repo: Path, state: Path) -> None:
    write(repo, "dirty.txt", "d\n")
    before = git(repo, "status", "--porcelain=v2").stdout
    source = Source(cfg(proj(repo)))
    service = make(state, source)
    with Running(service):
        assert wait_for(lambda: watching(state).get("proj") is True)
        source.config = cfg(proj(repo), require_approval=True)
        service.reload()
    assert git(repo, "status", "--porcelain=v2").stdout == before


# -- signalling ------------------------------------------------------------------


def test_signalling_without_an_instance_does_nothing(state: Path) -> None:
    sent: list[int] = []
    outcome, pid = signal_running(
        state, 10, signaller=lambda p, s: sent.append(s) or None
    )
    assert outcome is SignalOutcome.NOT_RUNNING and pid is None
    assert sent == []


def test_signalling_refuses_a_process_that_is_not_gitgatekeeper(state: Path) -> None:
    sent: list[int] = []
    with InstanceLock(state):  # this process is pytest, not GitGatekeeper
        outcome, pid = signal_running(
            state, 10, signaller=lambda p, s: sent.append(s) or None
        )
    assert outcome is SignalOutcome.REFUSED and pid == os.getpid()
    assert sent == []


def test_signalling_reports_a_missing_permission(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "gitgatekeeper.core.instance.looks_like_gitgatekeeper", lambda p: True
    )

    def deny(pid: int, signum: int) -> None:
        raise PermissionError

    with InstanceLock(state):
        outcome, _ = signal_running(state, 10, signaller=deny)
    assert outcome is SignalOutcome.NO_PERMISSION


def test_signalling_sends_to_a_gitgatekeeper_process(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "gitgatekeeper.core.instance.looks_like_gitgatekeeper", lambda p: True
    )
    sent: list[tuple[int, int]] = []
    with InstanceLock(state):
        outcome, pid = signal_running(
            state, 10, signaller=lambda p, s: sent.append((p, s)) or None
        )
    assert outcome is SignalOutcome.SENT
    assert sent == [(os.getpid(), 10)]


# -- the command -----------------------------------------------------------------


def put_status(state: Path, **fields: object) -> None:
    state.mkdir(parents=True, exist_ok=True)
    status_path(state).write_text(json.dumps(fields), encoding="utf-8")


def test_reload_when_nothing_runs(state: Path) -> None:
    result = runner.invoke(app, ["reload", "--state-dir", str(state)])
    assert result.exit_code == 1
    assert "not running" in result.output


def test_reload_refuses_an_instance_that_predates_it(state: Path) -> None:
    put_status(state, pid=1, projects=[])
    with InstanceLock(state):
        result = runner.invoke(app, ["reload", "--state-dir", str(state)])
    assert result.exit_code == 1
    assert "before `reload` existed" in result.output


def test_reload_never_signals_something_that_is_not_gitgatekeeper(state: Path) -> None:
    put_status(state, reload_supported=True, reload=None, projects=[])
    with InstanceLock(state):
        result = runner.invoke(app, ["reload", "--state-dir", str(state)])
    assert result.exit_code == 1
    assert "does not look like GitGatekeeper" in result.output


@pytest.fixture
def fake_service(state: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """Pretend a GitGatekeeper answers the signal by publishing ``answer``."""

    def install(answer: dict[str, object] | None) -> list[int]:
        sent: list[int] = []
        put_status(state, reload_supported=True, reload=None, projects=[])

        def fake(
            state_dir: Path, signum: int, **_: object
        ) -> tuple[SignalOutcome, int]:
            sent.append(signum)
            if answer is not None:
                put_status(state, reload_supported=True, reload=answer, projects=[])
            return SignalOutcome.SENT, 4242

        monkeypatch.setattr(cli, "signal_running", fake)
        return sent

    return install


def test_reload_reports_success(
    state: Path, fake_service: Callable[..., list[int]]
) -> None:
    sent = fake_service({"seq": 1, "ok": True, "detail": "added: other"})
    with InstanceLock(state):
        result = runner.invoke(app, ["reload", "--state-dir", str(state)])
    assert result.exit_code == 0, result.output
    assert "Reloaded" in result.output and "added: other" in result.output
    assert len(sent) == 1


def test_reload_reports_a_refusal_and_exits_non_zero(
    state: Path, fake_service: Callable[..., list[int]]
) -> None:
    fake_service({"seq": 1, "ok": False, "detail": "bad indentation"})
    with InstanceLock(state):
        result = runner.invoke(app, ["reload", "--state-dir", str(state)])
    assert result.exit_code == 1
    assert "Not reloaded" in result.output and "bad indentation" in result.output
    assert "kept" in result.output


def test_reload_ignores_an_answer_that_is_not_new(
    state: Path, fake_service: Callable[..., list[int]]
) -> None:
    fake_service(None)
    put_status(
        state,
        reload_supported=True,
        reload={"seq": 3, "ok": True, "detail": "old"},
        projects=[],
    )
    with InstanceLock(state):
        result = runner.invoke(
            app, ["reload", "--timeout", "1", "--state-dir", str(state)]
        )
    assert result.exit_code == 1
    assert "no answer" in result.output
    assert "old" not in result.output


# -- a real process ---------------------------------------------------------------


def test_real_process_reload(
    tmp_path: Path, state: Path, repo: Path, other: Path
) -> None:
    config_path = tmp_path / "projects.yaml"
    save_config(cfg(proj(repo), inactivity_minutes=1), config_path)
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
        assert wait_for(
            lambda: bool(read_status(state) and watching(state).get("proj")), 30
        ), "service did not come up"

        # an invalid file is refused and the service keeps running
        config_path.write_text("projects: [this is: not valid", encoding="utf-8")
        bad = subprocess.run(
            [*base, "reload", "--timeout", "30"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert bad.returncode == 1, bad.stdout + bad.stderr
        assert "Not reloaded" in bad.stdout + bad.stderr
        assert proc.poll() is None
        assert watching(state) == {"proj": True}

        # a valid one adds the second project
        save_config(cfg(proj(repo), proj(other), inactivity_minutes=1), config_path)
        good = subprocess.run(
            [*base, "reload", "--timeout", "30"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert good.returncode == 0, good.stdout + good.stderr
        assert "added: other" in good.stdout
        assert wait_for(lambda: watching(state) == {"proj": True, "other": True})

        stopped = subprocess.run(
            [*base, "stop", "--timeout", "20"],
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        assert proc.wait(timeout=20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        assert proc.stdout is not None
        proc.stdout.close()
