"""`gitgatekeeper check` findings and push retries."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gitgatekeeper.cli.main import app
from gitgatekeeper.config import AppConfig, ProjectConfig
from gitgatekeeper.core.doctor import Level, check_project
from gitgatekeeper.core.push_engine import PushOutcome, PushReason, PushResult
from gitgatekeeper.core.service import GitGatekeeperService

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    path = make_repo("work")
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    git(path, "config", "user.name", "Dev Person")
    git(path, "config", "user.email", "dev@example.com")
    write(path, "base.txt", "base\n")
    commit_all(path, "base")
    return path


def levels(config: AppConfig, project: ProjectConfig) -> list[Level]:
    return [c.level for c in check_project(config, project)]


def with_remote(repo: Path, tmp_path: Path, branch: str) -> None:
    bare = tmp_path / "r.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    if branch != "main":
        git(repo, "checkout", "-q", "-b", branch)
        git(repo, "push", "-q", "-u", "origin", branch)
    else:
        git(repo, "branch", "--set-upstream-to=origin/main", "main")


def test_not_a_repo(tmp_path: Path) -> None:
    project = ProjectConfig(name="x", path=tmp_path)
    config = AppConfig(projects=[project])
    assert levels(config, project) == [Level.FAIL]


def test_protected_branch_and_auto_push_off_warn(repo: Path) -> None:
    project = ProjectConfig(name="x", path=repo)
    items = check_project(AppConfig(projects=[project]), project)
    text = " ".join(i.text for i in items)
    assert "protected" in text and "auto_push is off" in text
    assert Level.FAIL not in {i.level for i in items}


def test_missing_upstream_fails_with_a_fix(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feat/x")
    project = ProjectConfig(name="x", path=repo, auto_push=True)
    items = check_project(AppConfig(projects=[project]), project)
    fail = [i for i in items if i.level is Level.FAIL]
    assert fail and "git push -u origin feat/x" in fail[0].fix


def test_no_remote_at_all_tells_you_to_create_one(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feat/x")
    project = ProjectConfig(name="x", path=repo, auto_push=True)
    fail = [
        i
        for i in check_project(AppConfig(projects=[project]), project)
        if i.level is Level.FAIL
    ]
    assert "git remote add origin <url>" in fail[0].fix


def test_the_fix_names_the_remote_that_exists(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feat/x")
    git(repo, "remote", "add", "github", "git@github.com:me/x.git")
    project = ProjectConfig(name="x", path=repo, auto_push=True)
    fail = [
        i
        for i in check_project(AppConfig(projects=[project]), project)
        if i.level is Level.FAIL
    ]
    assert fail[0].fix == "git push -u github feat/x"
    git(repo, "remote", "add", "origin", "git@github.com:me/y.git")
    fail = [
        i
        for i in check_project(AppConfig(projects=[project]), project)
        if i.level is Level.FAIL
    ]
    assert fail[0].fix == "git push -u origin feat/x"


def test_ready_project_is_all_ok(repo: Path, tmp_path: Path) -> None:
    with_remote(repo, tmp_path, "feat/x")
    write(repo, "a.txt", "a\n")
    commit_all(repo, "x")
    project = ProjectConfig(name="x", path=repo, auto_push=True)
    items = check_project(AppConfig(projects=[project]), project)
    assert {i.level for i in items} == {Level.OK}
    assert any("waiting to be pushed" in i.text for i in items)


def test_upstream_pointing_at_protected_branch_warns(
    repo: Path, tmp_path: Path
) -> None:
    with_remote(repo, tmp_path, "main")
    git(repo, "checkout", "-q", "-b", "feat/x")
    git(repo, "config", "branch.feat/x.remote", "origin")
    git(repo, "config", "branch.feat/x.merge", "refs/heads/main")
    project = ProjectConfig(name="x", path=repo, auto_push=True)
    items = check_project(AppConfig(projects=[project]), project)
    assert any("upstream branch 'main' is protected" in i.text for i in items)


def test_cli_check_exit_code(repo: Path, tmp_path: Path) -> None:
    cfg = tmp_path / "projects.yaml"
    cfg.write_text(f"projects:\n  - name: p\n    path: {repo}\n    auto_push: true\n")
    git(repo, "checkout", "-q", "-b", "feat/x")
    result = CliRunner().invoke(app, ["check", "--config", str(cfg)])
    assert result.exit_code == 1
    assert "git push -u origin feat/x" in result.output


# -- retries ----------------------------------------------------------------------
class FakePush:
    def __init__(self, results: list[PushResult]) -> None:
        self.results = results
        self.calls = 0

    def run(self, repo: Path) -> PushResult:
        self.calls += 1
        return self.results.pop(0) if self.results else self.results_default(repo)

    @staticmethod
    def results_default(repo: Path) -> PushResult:
        return PushResult(PushOutcome.NOTHING_TO_PUSH, repo)


def failure(repo: Path, reason: PushReason) -> PushResult:
    return PushResult(PushOutcome.FAILED, repo, reason, "x")


def make_service(
    repo: Path, state: Path, push: FakePush, delays: tuple[float, ...]
) -> GitGatekeeperService:
    config = AppConfig(
        projects=[ProjectConfig(name="p", path=repo, auto_push=True)],
        protected_branches=[],
    )
    return GitGatekeeperService(
        config,
        state_dir=state,
        push_engine=push,  # type: ignore[arg-type]
        retry_delays=delays,
        status_interval=0.1,
    )


def wait_for(cond, timeout: float = 5.0) -> bool:  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_transient_failure_is_retried_until_it_succeeds(
    repo: Path, tmp_path: Path
) -> None:
    push = FakePush(
        [
            failure(repo, PushReason.NETWORK),  # first cycle
            failure(repo, PushReason.TIMEOUT),  # first retry
        ]
    )
    service = make_service(repo, tmp_path / "s", push, (0.1, 0.1, 0.1))
    service.process("p")
    assert push.calls == 1 and "p" in service._retry_due
    for _ in range(40):
        service._start_due_retries()
        time.sleep(0.05)
    assert wait_for(lambda: push.calls >= 3 and "p" not in service._retry_due)
    assert push.calls == 3  # network, timeout, then nothing-to-push stops it


def test_permanent_failure_is_not_retried(repo: Path, tmp_path: Path) -> None:
    push = FakePush([failure(repo, PushReason.REJECTED)])
    service = make_service(repo, tmp_path / "s", push, (0.05,))
    service.process("p")
    assert service._retry_due == {}


def test_retries_stop_after_the_last_delay(repo: Path, tmp_path: Path) -> None:
    push = FakePush([failure(repo, PushReason.NETWORK)] * 10)
    service = make_service(repo, tmp_path / "s", push, (0.05, 0.05))
    service.process("p")
    for _ in range(60):
        service._start_due_retries()
        time.sleep(0.05)
    assert wait_for(lambda: not service._retry_running)
    assert push.calls == 3  # first try + two retries
    assert service._retry_due == {}


def test_a_crashing_retry_does_not_loop(repo: Path, tmp_path: Path) -> None:
    class Boom(FakePush):
        def run(self, repo: Path) -> PushResult:
            self.calls += 1
            if self.calls == 1:
                return failure(repo, PushReason.NETWORK)
            raise RuntimeError("boom")

    push = Boom([])
    service = make_service(repo, tmp_path / "s", push, (0.05, 0.05))
    service.process("p")
    for _ in range(30):
        service._start_due_retries()
        time.sleep(0.05)
    assert wait_for(lambda: not service._retry_running)
    assert push.calls == 2 and service._retry_due == {}


# -- remote probe ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("output", "level", "needle"),
    [
        ("Host key verification failed.", Level.FAIL, "host key"),
        ("git@gitlab.com: Permission denied (publickey).", Level.FAIL, "SSH key"),
        ("remote: Repository not found.", Level.FAIL, "authenticate"),
        ("fatal: Could not resolve host: github.com", Level.WARN, "cannot reach"),
        ("fatal: something odd", Level.WARN, "could not probe"),
    ],
)
def test_remote_failures_are_explained(output: str, level: Level, needle: str) -> None:
    from gitgatekeeper.core.doctor import explain_remote_failure

    check = explain_remote_failure(output, "origin")
    assert check.level is level and needle in check.text


def test_probe_succeeds_against_a_reachable_remote(repo: Path, tmp_path: Path) -> None:
    with_remote(repo, tmp_path, "feat/x")
    project = ProjectConfig(name="x", path=repo, auto_push=True)
    items = check_project(AppConfig(projects=[project]), project, probe_remote=True)
    assert any("reachable and accepts you" in i.text for i in items)
    assert Level.FAIL not in {i.level for i in items}


def test_probe_reports_a_broken_remote_and_offline_skips_it(
    repo: Path, tmp_path: Path
) -> None:
    with_remote(repo, tmp_path, "feat/x")
    git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    project = ProjectConfig(name="x", path=repo, auto_push=True)
    config = AppConfig(projects=[project])
    probed = check_project(config, project, probe_remote=True)
    assert any("probe" in i.text or "authenticate" in i.text for i in probed)
    quiet = check_project(config, project)
    assert not any("reachable" in i.text or "probe" in i.text for i in quiet)


def test_cli_check_offline_flag_is_accepted(repo: Path, tmp_path: Path) -> None:
    cfg = tmp_path / "projects.yaml"
    cfg.write_text(f"projects:\n  - name: p\n    path: {repo}\n")
    result = CliRunner().invoke(app, ["check", "--offline", "--config", str(cfg)])
    assert result.exit_code == 0, result.output


def test_check_warns_when_pending_files_exceed_the_limit(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feat/x")
    for i in range(7):
        write(repo, f"f{i}.txt", "x\n")
    project = ProjectConfig(name="x", path=repo, max_files_per_commit=5)
    items = check_project(AppConfig(projects=[project]), project)
    assert any("exceed the limit of 5" in i.text for i in items)
    raised = ProjectConfig(name="x", path=repo, max_files_per_commit=50)
    ok_items = check_project(AppConfig(projects=[raised]), raised)
    assert not any("exceed the limit" in i.text for i in ok_items)
