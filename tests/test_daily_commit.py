"""The end-of-day commit: who gets one, who does not, and when it is due."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from gitgatekeeper.config import AppConfig, ProjectConfig
from gitgatekeeper.config.loader import load_config, save_config
from gitgatekeeper.core.service import GitGatekeeperService
from gitgatekeeper.storage import HistoryStore

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    path = make_repo("work")
    git(path, "symbolic-ref", "HEAD", "refs/heads/feat/x")
    git(path, "config", "user.name", "Dev Person")
    git(path, "config", "user.email", "dev@example.com")
    write(path, "base.txt", "base\n")
    commit_all(path, "base")
    return path


def make(repo: Path, tmp_path: Path, **config: object) -> GitGatekeeperService:
    project = ProjectConfig(name="p", path=repo)
    cfg = AppConfig(projects=[project], **config)  # type: ignore[arg-type]
    return GitGatekeeperService(cfg, state_dir=tmp_path / "state")


def count(repo: Path) -> int:
    return int(git(repo, "rev-list", "--count", "HEAD").stdout)


def now() -> datetime:
    return datetime.now().astimezone()


def age(repo: Path, name: str, days: int) -> None:
    moved = (now() - timedelta(days=days)).timestamp()
    os.utime(repo / name, (moved, moved))


# -- configuration ---------------------------------------------------------------
def test_defaults_are_on_just_before_midnight() -> None:
    config = AppConfig()
    assert config.daily_commit is True
    assert config.daily_commit_time == "23:55"


@pytest.mark.parametrize("value", ["24:00", "9:30", "23:60", "noon", "", "23:5"])
def test_bad_times_are_rejected(value: str) -> None:
    with pytest.raises(ValidationError):
        AppConfig(daily_commit_time=value)


@pytest.mark.parametrize("value", ["00:00", "07:05", "23:59"])
def test_good_times_are_accepted(value: str) -> None:
    assert AppConfig(daily_commit_time=value).daily_commit_time == value


def test_project_overrides_the_global_switch(tmp_path: Path) -> None:
    on = ProjectConfig(name="a", path=tmp_path / "a")
    off = ProjectConfig(name="b", path=tmp_path / "b", daily_commit=False)
    config = AppConfig(projects=[on, off])
    assert config.effective_daily_commit(on) is True
    assert config.effective_daily_commit(off) is False
    muted = AppConfig(daily_commit=False, projects=[on])
    assert muted.effective_daily_commit(on) is False
    forced = ProjectConfig(name="c", path=tmp_path / "c", daily_commit=True)
    assert AppConfig(daily_commit=False).effective_daily_commit(forced) is True


def test_settings_survive_save_and_load(tmp_path: Path) -> None:
    project = ProjectConfig(name="a", path=tmp_path / "a", daily_commit=False)
    config = AppConfig(daily_commit_time="22:30", projects=[project])
    target = tmp_path / "c.yaml"
    save_config(config, target)
    loaded = load_config(target)
    assert loaded.daily_commit_time == "22:30"
    assert loaded.projects[0].daily_commit is False


# -- store -----------------------------------------------------------------------
def test_store_knows_if_a_commit_happened_since(repo: Path, tmp_path: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feat/y")
    service = make(repo, tmp_path)
    write(repo, "a.txt", "a\n")
    service.process("p")
    store: HistoryStore = service._store
    assert store.has_commit_since("p", now() - timedelta(minutes=1)) is True
    assert store.has_commit_since("p", now() + timedelta(minutes=1)) is False
    assert store.has_commit_since("other", now() - timedelta(days=1)) is False


# -- when it is due --------------------------------------------------------------
def test_due_only_from_the_configured_time(repo: Path, tmp_path: Path) -> None:
    service = make(repo, tmp_path, daily_commit_time="23:55")
    day = now().replace(hour=0, minute=0, second=0, microsecond=0)
    assert service.daily_commit_due(day.replace(hour=23, minute=54)) is False
    assert service.daily_commit_due(day.replace(hour=23, minute=55)) is True
    assert service.daily_commit_due(day.replace(hour=23, minute=59)) is True
    assert service.daily_commit_due(day.replace(hour=0, minute=1)) is False


def test_due_once_per_day(repo: Path, tmp_path: Path) -> None:
    service = make(repo, tmp_path, daily_commit_time="00:00")
    moment = now()
    assert service.daily_commit_due(moment) is True
    service._daily_done = moment.date()
    assert service.daily_commit_due(moment) is False
    assert service.daily_commit_due(moment + timedelta(days=1)) is True


def test_never_due_when_every_project_opts_out(repo: Path, tmp_path: Path) -> None:
    service = make(repo, tmp_path, daily_commit=False, daily_commit_time="00:00")
    assert service.daily_commit_due(now()) is False


def test_the_loop_hook_starts_one_run_per_day(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make(repo, tmp_path, daily_commit_time="00:00")
    calls: list[datetime] = []
    monkeypatch.setattr(service, "run_daily_commit", lambda n: calls.append(n) or [])
    service._start_daily_commit()
    assert service._daily_thread is not None
    service._daily_thread.join(timeout=5)
    service._start_daily_commit()
    if service._daily_thread is not None:
        service._daily_thread.join(timeout=5)
    assert len(calls) == 1


def test_a_crash_in_the_daily_run_does_not_escape(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make(repo, tmp_path)

    def boom(_now: datetime) -> list[str]:
        raise RuntimeError("boom")

    monkeypatch.setattr(service, "run_daily_commit", boom)
    service._daily_guarded(now())  # must not raise


# -- who gets a commit -----------------------------------------------------------
def test_a_project_worked_on_today_without_a_commit_gets_one(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "a.txt", "a\n")
    service = make(repo, tmp_path)
    assert service.run_daily_commit(now()) == ["p"]
    assert count(repo) == 2
    assert len(service._store.recent_commits("p", 5)) == 1


def test_a_project_that_already_has_a_commit_today_is_left_alone(
    repo: Path, tmp_path: Path
) -> None:
    service = make(repo, tmp_path)
    write(repo, "a.txt", "a\n")
    service.process("p")
    write(repo, "b.txt", "b\n")
    assert service.run_daily_commit(now()) == []
    assert count(repo) == 2


def test_the_day_boundary_decides_what_counts_as_today(
    repo: Path, tmp_path: Path
) -> None:
    service = make(repo, tmp_path)
    write(repo, "a.txt", "a\n")
    service.process("p")
    write(repo, "b.txt", "b\n")
    tomorrow = now() + timedelta(days=1)
    # Seen from tomorrow, that commit is yesterday's -- but b.txt is also old.
    assert service.run_daily_commit(tomorrow) == []
    age(repo, "b.txt", 0)
    future = now().replace(hour=0, minute=0, second=0, microsecond=0)
    assert service.run_daily_commit(future) == []  # same day: still has a commit


def test_nothing_pending_means_nothing_to_do(repo: Path, tmp_path: Path) -> None:
    assert make(repo, tmp_path).run_daily_commit(now()) == []
    assert count(repo) == 1


def test_a_protected_branch_is_never_touched(repo: Path, tmp_path: Path) -> None:
    git(repo, "checkout", "-q", "-b", "main")
    write(repo, "a.txt", "a\n")
    service = make(repo, tmp_path)
    assert service.run_daily_commit(now()) == []
    assert count(repo) == 1
    assert service._store.recent_events("p", limit=5) == []


def test_old_pending_work_is_not_todays_work(repo: Path, tmp_path: Path) -> None:
    write(repo, "a.txt", "a\n")
    age(repo, "a.txt", 3)
    service = make(repo, tmp_path)
    assert service.run_daily_commit(now()) == []
    assert count(repo) == 1


def test_activity_seen_today_counts_even_without_a_fresh_timestamp(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "a.txt", "a\n")
    age(repo, "a.txt", 3)
    service = make(repo, tmp_path)
    service._touched["p"] = now().date()
    assert service.run_daily_commit(now()) == ["p"]
    assert count(repo) == 2


def test_activity_from_yesterday_does_not_count(repo: Path, tmp_path: Path) -> None:
    write(repo, "a.txt", "a\n")
    age(repo, "a.txt", 3)
    service = make(repo, tmp_path)
    service._touched["p"] = (now() - timedelta(days=1)).date()
    assert service.run_daily_commit(now()) == []


def test_a_project_can_opt_out(repo: Path, tmp_path: Path) -> None:
    write(repo, "a.txt", "a\n")
    project = ProjectConfig(name="p", path=repo, daily_commit=False)
    service = GitGatekeeperService(
        AppConfig(projects=[project]), state_dir=tmp_path / "state"
    )
    assert service.run_daily_commit(now()) == []
    assert count(repo) == 1


def test_one_failing_project_does_not_stop_the_others(
    make_repo: RepoFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = []
    for name in ("one", "two"):
        path = make_repo(name)
        git(path, "symbolic-ref", "HEAD", "refs/heads/feat/x")
        git(path, "config", "user.name", "Dev")
        git(path, "config", "user.email", "d@example.com")
        write(path, "base.txt", "base\n")
        commit_all(path, "base")
        write(path, "a.txt", "a\n")
        paths.append(path)
    projects = [ProjectConfig(name=p.name, path=p) for p in paths]
    service = GitGatekeeperService(
        AppConfig(projects=projects), state_dir=tmp_path / "state"
    )
    real = service.process

    def flaky(name: str):  # type: ignore[no-untyped-def]
        if name == "one":
            raise RuntimeError("boom")
        return real(name)

    monkeypatch.setattr(service, "process", flaky)
    assert service.run_daily_commit(now()) == ["two"]
    assert count(paths[1]) == 2
