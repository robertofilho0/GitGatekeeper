"""The service end to end: real repositories, real engines, short timings."""

from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from gitgatekeeper.config import AppConfig, ProjectConfig
from gitgatekeeper.core import (
    AlreadyRunningError,
    CommitEngine,
)
from gitgatekeeper.core.service import (
    GitGatekeeperService,
    ServiceError,
    history_path,
    read_status,
    status_path,
)
from gitgatekeeper.storage import HistoryStore

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write

QUIET = 0.6  # seconds of inactivity before a cycle in these tests


def wait_for(condition: Callable[[], bool], timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def init_repo(repo: Path) -> Path:
    git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    git(repo, "config", "user.name", "Dev Person")
    git(repo, "config", "user.email", "dev@example.com")
    write(repo, "base.txt", "base\n")
    commit_all(repo, "base")
    return repo


def with_remote(repo: Path, tmp_path: Path, name: str = "remote") -> Path:
    remote = tmp_path / f"{name}.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True
    )
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "-u", "origin", "main")
    return remote


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def commit_count(repo: Path) -> int:
    return int(git(repo, "rev-list", "--count", "HEAD").stdout)


class Running:
    """A service running in a thread, stopped cleanly on exit."""

    def __init__(self, service: GitGatekeeperService) -> None:
        self.service = service
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            self.service.run()
        except BaseException as exc:
            self.error = exc

    def __enter__(self) -> Running:
        self.thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.service.request_stop()
        self.thread.join(timeout=30)
        assert not self.thread.is_alive(), "service did not stop"


def make_service(
    projects: list[ProjectConfig],
    state: Path,
    *,
    auto_push: bool = False,
    protected: list[str] | None = None,
    **kwargs: object,
) -> GitGatekeeperService:
    config = AppConfig(
        projects=projects, auto_push=auto_push, protected_branches=protected or []
    )
    options: dict[str, object] = {
        "thresholds": {p.name: QUIET for p in projects},
        "debounce": 0.1,
        "max_wait": 0.5,
        "status_interval": 0.2,
    }
    options.update(kwargs)
    return GitGatekeeperService(config, state_dir=state, **options)  # type: ignore[arg-type]


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    return init_repo(make_repo("proj"))


def project(repo: Path, **kw: object) -> ProjectConfig:
    return ProjectConfig(name=repo.name, path=repo, **kw)  # type: ignore[arg-type]


@pytest.fixture
def store_of(state: Path) -> Iterator[Callable[[], HistoryStore]]:
    yield lambda: HistoryStore.open(history_path(state))


# -- construction ----------------------------------------------------------------------


def test_refuses_to_start_without_enabled_projects(repo: Path, state: Path) -> None:
    with pytest.raises(ServiceError, match="no enabled projects"):
        make_service([], state)
    with pytest.raises(ServiceError):
        make_service([project(repo, enabled=False)], state)


def test_unusable_history_database_is_a_start_error(repo: Path, state: Path) -> None:
    state.mkdir()
    history_path(state).mkdir()  # a directory where the database file should be
    with pytest.raises(ServiceError, match="history"):
        make_service([project(repo)], state)


def test_status_interval_must_be_positive(repo: Path, state: Path) -> None:
    with pytest.raises(ValueError):
        make_service([project(repo)], state, status_interval=0)


# -- the cycle -------------------------------------------------------------------------


def test_commits_after_inactivity_and_records_history(
    repo: Path, state: Path, store_of: Callable[[], HistoryStore]
) -> None:
    before = commit_count(repo)
    with Running(make_service([project(repo)], state)):
        time.sleep(0.5)  # let the watcher settle
        write(repo, "feature.py", "def add(a, b):\n    return a + b\n")
        assert wait_for(lambda: commit_count(repo) > before)
        assert wait_for(lambda: store_of().last_commit(repo.name) is not None)
    last = store_of().last_commit(repo.name)
    assert last is not None
    assert last.oid == head(repo)
    assert "feature.py" in last.files
    assert git(repo, "status", "--porcelain").stdout == ""


def test_commit_message_names_what_changed_using_the_project_layout(
    repo: Path, state: Path, store_of: Callable[[], HistoryStore]
) -> None:
    write(repo, "src/pkg/__init__.py", "")
    write(
        repo,
        "src/pkg/billing/tax.py",
        "class Tax:\n    def rate(self):\n        return 1\n",
    )
    commit_all(repo, "add billing")
    before = commit_count(repo)
    write(
        repo,
        "src/pkg/billing/tax.py",
        "class Tax:\n    def rate(self):\n        return 2\n",
    )
    with Running(make_service([project(repo)], state)):
        assert wait_for(lambda: commit_count(repo) > before)
        assert wait_for(lambda: store_of().last_commit(repo.name) is not None)
    last = store_of().last_commit(repo.name)
    assert last is not None
    assert last.scope == "billing"
    assert "Tax.rate" in last.subject


def test_user_defined_modules_decide_the_scope(
    repo: Path, state: Path, store_of: Callable[[], HistoryStore]
) -> None:
    write(repo, "src/pkg/billing/tax.py", "x = 1\n")
    commit_all(repo, "add tax")
    before = commit_count(repo)
    write(repo, "src/pkg/billing/tax.py", "x = 2\n")
    proj = project(repo, modules={"payments": ["src/pkg/billing"]})
    with Running(make_service([proj], state)):
        assert wait_for(lambda: commit_count(repo) > before)
        assert wait_for(lambda: store_of().last_commit(repo.name) is not None)
    last = store_of().last_commit(repo.name)
    assert last is not None and last.scope == "payments"


def test_does_not_commit_while_the_user_keeps_working(repo: Path, state: Path) -> None:
    before = commit_count(repo)
    with Running(make_service([project(repo)], state, thresholds={repo.name: 3.0})):
        time.sleep(0.5)
        end = time.monotonic() + 2.0
        n = 0
        while time.monotonic() < end:
            write(repo, "busy.txt", f"{n}\n")
            n += 1
            time.sleep(0.2)
        assert commit_count(repo) == before


def test_each_cycle_after_the_first_commits_new_work(repo: Path, state: Path) -> None:
    before = commit_count(repo)
    with Running(make_service([project(repo)], state)):
        time.sleep(0.5)
        write(repo, "one.txt", "1\n")
        assert wait_for(lambda: commit_count(repo) == before + 1)
        write(repo, "two.txt", "2\n")
        assert wait_for(lambda: commit_count(repo) == before + 2)


def test_user_staged_files_are_preserved(
    repo: Path, state: Path, store_of: Callable[[], HistoryStore]
) -> None:
    before = commit_count(repo)
    write(repo, "mine.txt", "user's own work\n")
    git(repo, "add", "mine.txt")
    write(repo, "agent.py", "x = 1\n")
    with Running(make_service([project(repo)], state)):
        assert wait_for(lambda: commit_count(repo) > before)
    committed = git(repo, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert "agent.py" in committed
    assert "mine.txt" not in committed
    assert git(repo, "diff", "--cached", "--name-only").stdout.split() == ["mine.txt"]


def test_secrets_are_never_committed_and_are_reported(
    repo: Path, state: Path, store_of: Callable[[], HistoryStore]
) -> None:
    before = commit_count(repo)
    write(repo, "settings.py", 'KEY = "' + "AK" + "IA" + 'ABCDEFGHIJKLMNOP"\n')
    with Running(make_service([project(repo)], state)):
        assert wait_for(lambda: store_of().last_event(repo.name) is not None)
    assert commit_count(repo) == before
    event = store_of().last_event(repo.name)
    assert event is not None
    assert event.reason == "possible-secret"


def test_nothing_to_commit_is_not_recorded(
    repo: Path, state: Path, store_of: Callable[[], HistoryStore]
) -> None:
    svc = make_service([project(repo)], state)
    report = svc.process(repo.name)
    assert report.commit.outcome.value == "nothing-to-commit"
    assert report.push is None
    assert store_of().recent_events() == []
    assert store_of().recent_commits() == []


def test_disabled_projects_are_ignored(make_repo: RepoFactory, state: Path) -> None:
    on = init_repo(make_repo("on"))
    off = init_repo(make_repo("off"))
    write(off, "pending.txt", "x\n")
    before = commit_count(off)
    with Running(make_service([project(on), project(off, enabled=False)], state)):
        time.sleep(QUIET * 3)
    assert commit_count(off) == before


def test_one_failing_project_does_not_stop_the_others(
    make_repo: RepoFactory, state: Path
) -> None:
    good = init_repo(make_repo("good"))
    bad = init_repo(make_repo("bad"))
    real = CommitEngine(lock_dir=state / "locks")

    class Flaky:
        def run(self, repo: Path):  # type: ignore[no-untyped-def]
            if repo == bad:
                raise RuntimeError("engine blew up")
            return real.run(repo)

        def run_all(self, repo: Path):  # type: ignore[no-untyped-def]
            return [self.run(repo)]

    write(bad, "b.txt", "b\n")
    write(good, "g.txt", "g\n")
    before = commit_count(good)
    with Running(
        make_service(
            [project(bad), project(good)],
            state,
            commit_engine=Flaky(),  # type: ignore[arg-type]
        )
    ) as running:
        assert wait_for(lambda: commit_count(good) > before)
        assert running.thread.is_alive()


# -- push ------------------------------------------------------------------------------


def test_auto_push_publishes_the_commit(
    repo: Path, state: Path, tmp_path: Path, store_of: Callable[[], HistoryStore]
) -> None:
    remote = with_remote(repo, tmp_path)
    write(repo, "pushed.txt", "p\n")
    with Running(make_service([project(repo, auto_push=True)], state)):
        assert wait_for(
            lambda: (c := store_of().last_commit(repo.name)) is not None and c.pushed
        )
    remote_head = git(remote, "rev-parse", "refs/heads/main").stdout.strip()
    assert remote_head == head(repo)


def test_without_auto_push_nothing_is_published(
    repo: Path, state: Path, tmp_path: Path, store_of: Callable[[], HistoryStore]
) -> None:
    remote = with_remote(repo, tmp_path)
    before = git(remote, "rev-parse", "refs/heads/main").stdout.strip()
    write(repo, "local.txt", "l\n")
    with Running(make_service([project(repo)], state)):
        assert wait_for(lambda: store_of().last_commit(repo.name) is not None)
    assert git(remote, "rev-parse", "refs/heads/main").stdout.strip() == before
    last = store_of().last_commit(repo.name)
    assert last is not None and not last.pushed


def test_auto_push_never_publishes_the_users_own_commits(
    repo: Path, state: Path, tmp_path: Path
) -> None:
    remote = with_remote(repo, tmp_path)
    before = git(remote, "rev-parse", "refs/heads/main").stdout.strip()
    write(repo, "theirs.txt", "t\n")
    commit_all(repo, "user commit")  # made by the user, unknown to GitGatekeeper
    with Running(make_service([project(repo, auto_push=True)], state)):
        time.sleep(QUIET * 4)
    assert git(remote, "rev-parse", "refs/heads/main").stdout.strip() == before


def test_push_failure_keeps_the_local_commit(
    repo: Path, state: Path, tmp_path: Path, store_of: Callable[[], HistoryStore]
) -> None:
    remote = with_remote(repo, tmp_path)
    git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    write(repo, "keep.txt", "k\n")
    before = commit_count(repo)
    with Running(make_service([project(repo, auto_push=True)], state)):
        assert wait_for(lambda: len(store_of().recent_events()) >= 2)
    assert commit_count(repo) == before + 1
    kinds = {e.kind: e for e in store_of().recent_events()}
    assert kinds["commit"].outcome == "committed"
    assert kinds["push"].outcome == "failed"
    assert remote.exists()


# -- restart recovery ------------------------------------------------------------------


def test_pending_work_found_at_startup_is_committed(repo: Path, state: Path) -> None:
    write(repo, "left_over.txt", "from before the restart\n")
    before = commit_count(repo)
    with Running(make_service([project(repo)], state)):
        assert wait_for(lambda: commit_count(repo) > before)


def test_unpublished_commits_at_startup_are_pushed_when_owned(
    repo: Path, state: Path, tmp_path: Path, store_of: Callable[[], HistoryStore]
) -> None:
    remote = with_remote(repo, tmp_path)
    # First run: auto-push off, so the commit stays local.
    write(repo, "first.txt", "1\n")
    with Running(make_service([project(repo)], state)):
        assert wait_for(lambda: store_of().last_commit(repo.name) is not None)
    assert git(remote, "rev-parse", "refs/heads/main").stdout.strip() != head(repo)
    # Second run with auto-push on: nothing is dirty, but a commit is waiting.
    with Running(make_service([project(repo, auto_push=True)], state)):
        assert wait_for(
            lambda: (
                git(remote, "rev-parse", "refs/heads/main").stdout.strip() == head(repo)
            )
        )


def test_clean_repository_at_startup_causes_no_cycle(
    repo: Path, state: Path, store_of: Callable[[], HistoryStore]
) -> None:
    before = commit_count(repo)
    with Running(make_service([project(repo)], state)):
        time.sleep(QUIET * 3)
    assert commit_count(repo) == before
    assert store_of().recent_events() == []


# -- lifecycle -------------------------------------------------------------------------


def test_a_second_instance_is_refused(repo: Path, state: Path) -> None:
    with Running(make_service([project(repo)], state)) as first:
        assert wait_for(lambda: status_path(state).exists())
        second = make_service([project(repo)], state)
        with pytest.raises(AlreadyRunningError):
            second.run()
        assert first.thread.is_alive()


def test_the_instance_lock_is_released_on_stop(repo: Path, state: Path) -> None:
    with Running(make_service([project(repo)], state)):
        assert wait_for(lambda: status_path(state).exists())
    with Running(make_service([project(repo)], state)) as again:
        assert wait_for(lambda: status_path(state).exists())
        assert again.error is None


def test_status_file_is_written_private_and_removed_on_stop(
    repo: Path, state: Path
) -> None:
    with Running(make_service([project(repo)], state)):
        assert wait_for(lambda: read_status(state) is not None)
        data = read_status(state)
        assert data is not None
        assert (status_path(state).stat().st_mode & 0o777) == 0o600
        [entry] = data["projects"]  # type: ignore[misc]
        assert entry["name"] == repo.name
        assert entry["watching"] is True
        assert entry["state"] == "idle"
        assert entry["auto_push"] is False
    assert not status_path(state).exists()
    assert read_status(state) is None


def test_status_file_shows_a_pending_countdown(repo: Path, state: Path) -> None:
    svc = make_service([project(repo)], state, thresholds={repo.name: 30.0})
    with Running(svc):
        time.sleep(0.5)
        write(repo, "pending.txt", "p\n")

        def pending() -> bool:
            data = read_status(state)
            if not data:
                return False
            entry = data["projects"][0]  # type: ignore[index]
            return entry["state"] == "pending" and entry["remaining_seconds"] > 0

        assert wait_for(pending)


def test_stop_waits_for_nothing_when_idle(repo: Path, state: Path) -> None:
    running = Running(make_service([project(repo)], state))
    running.__enter__()
    assert wait_for(lambda: status_path(state).exists())
    started = time.monotonic()
    running.__exit__()
    assert time.monotonic() - started < 10
    assert running.error is None


def test_run_can_be_stopped_before_it_starts_working(repo: Path, state: Path) -> None:
    svc = make_service([project(repo)], state)
    svc.request_stop()
    done = threading.Thread(target=svc.run, daemon=True)
    done.start()
    # run() clears the flag on entry; stopping again must still end it.
    time.sleep(0.3)
    svc.request_stop()
    done.join(timeout=15)
    assert not done.is_alive()


def test_unwatchable_project_is_reported_not_fatal(
    make_repo: RepoFactory, state: Path
) -> None:
    good = init_repo(make_repo("good"))
    ghost = init_repo(make_repo("ghost"))
    cfg = [project(good), project(ghost)]
    svc = make_service(cfg, state)
    import shutil

    shutil.rmtree(ghost)
    with Running(svc) as running:
        assert wait_for(lambda: read_status(state) is not None)
        data = read_status(state)
        assert data is not None
        by_name = {p["name"]: p for p in data["projects"]}  # type: ignore[union-attr]
        assert by_name["good"]["watching"] is True
        assert by_name["ghost"]["watching"] is False
        assert by_name["ghost"]["error"]
        assert running.thread.is_alive()
