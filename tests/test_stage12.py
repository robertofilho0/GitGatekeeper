"""Protected branches and split commits against real repositories."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gitgatekeeper.config import AppConfig, ProjectConfig
from gitgatekeeper.core.commit_engine import CommitEngine, Outcome, Reason
from gitgatekeeper.core.grouping import group_paths
from gitgatekeeper.core.push_engine import PushEngine, PushOutcome, PushReason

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


def count(repo: Path) -> int:
    return int(git(repo, "rev-list", "--count", "HEAD").stdout)


def protect(patterns: list[str]):  # type: ignore[no-untyped-def]
    from fnmatch import fnmatchcase

    return lambda root, branch: any(fnmatchcase(branch, p) for p in patterns)


def engine(tmp_path: Path, **kw):  # type: ignore[no-untyped-def]
    return CommitEngine(lock_dir=tmp_path / "locks", **kw)


# -- config ------------------------------------------------------------------
def test_defaults_protect_main_and_master_and_split() -> None:
    config = AppConfig()
    assert config.protected_branches == ["main", "master"]
    assert config.split_commits is True


def test_project_overrides_global_protection(tmp_path: Path) -> None:
    config = AppConfig(
        projects=[
            ProjectConfig(name="a", path=tmp_path / "a", protected_branches=[]),
            ProjectConfig(name="b", path=tmp_path / "b", split_commits=False),
        ]
    )
    a, b = config.projects
    assert config.effective_protected_branches(a) == []
    assert config.effective_protected_branches(b) == ["main", "master"]
    assert config.effective_split_commits(b) is False
    assert config.effective_split_commits(a) is True


def test_blank_branch_pattern_is_rejected() -> None:
    with pytest.raises(ValueError, match="blank"):
        AppConfig(protected_branches=["main", " "])


# -- commit protection ---------------------------------------------------------
def test_never_commits_on_a_protected_branch(repo: Path, tmp_path: Path) -> None:
    write(repo, "a.txt", "a\n")
    before = count(repo)
    result = engine(tmp_path, is_protected=protect(["main"])).run(repo)
    assert result.outcome is Outcome.SKIPPED
    assert result.reason is Reason.PROTECTED_BRANCH
    assert count(repo) == before
    assert git(repo, "diff", "--cached", "--name-only").stdout == ""
    assert (repo / "a.txt").exists()


def test_glob_patterns_and_other_branches(repo: Path, tmp_path: Path) -> None:
    git(repo, "checkout", "-q", "-b", "release/1.0")
    write(repo, "a.txt", "a\n")
    protected = engine(tmp_path, is_protected=protect(["release/*"])).run(repo)
    assert protected.reason is Reason.PROTECTED_BRANCH
    git(repo, "checkout", "-q", "-b", "feat/x")
    done = engine(tmp_path, is_protected=protect(["main", "release/*"])).run(repo)
    assert done.outcome is Outcome.COMMITTED


def test_failing_protection_check_refuses(repo: Path, tmp_path: Path) -> None:
    def broken(root: Path, branch: str) -> bool:
        raise RuntimeError("boom")

    write(repo, "a.txt", "a\n")
    result = engine(tmp_path, is_protected=broken).run(repo)
    assert result.reason is Reason.PROTECTED_BRANCH


def test_protected_branch_with_no_changes_stays_quiet(
    repo: Path, tmp_path: Path
) -> None:
    result = engine(tmp_path, is_protected=protect(["main"])).run(repo)
    assert result.outcome is Outcome.NOTHING_TO_COMMIT


# -- push protection ------------------------------------------------------------
def remote_setup(repo: Path, tmp_path: Path, local: str, remote_branch: str) -> None:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    if local != "main":
        git(repo, "checkout", "-q", "-b", local)
    git(repo, "config", f"branch.{local}.remote", "origin")
    git(repo, "config", f"branch.{local}.merge", f"refs/heads/{remote_branch}")
    git(repo, "fetch", "-q", "origin")


def test_push_refused_on_protected_local_branch(repo: Path, tmp_path: Path) -> None:
    remote_setup(repo, tmp_path, "main", "main")
    git(repo, "branch", "--set-upstream-to=origin/main", "main")
    write(repo, "a.txt", "a\n")
    commit_all(repo, "x")
    result = PushEngine(
        lock_dir=tmp_path / "locks", is_protected=protect(["main"])
    ).run(repo)
    assert result.outcome is PushOutcome.SKIPPED
    assert result.reason is PushReason.PROTECTED_BRANCH
    bare = tmp_path / "remote.git"
    remote_head = subprocess.run(
        ["git", "-C", str(bare), "rev-list", "--count", "main"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert remote_head == "1"


def test_push_refused_when_feature_tracks_a_protected_remote_branch(
    repo: Path, tmp_path: Path
) -> None:
    remote_setup(repo, tmp_path, "feat/x", "main")
    write(repo, "a.txt", "a\n")
    commit_all(repo, "x")
    result = PushEngine(
        lock_dir=tmp_path / "locks", is_protected=protect(["main"])
    ).run(repo)
    assert result.reason is PushReason.PROTECTED_BRANCH


def test_push_allowed_on_unprotected_branch(repo: Path, tmp_path: Path) -> None:
    remote_setup(repo, tmp_path, "feat/x", "feat/x")
    git(repo, "push", "-q", "origin", "feat/x")
    git(repo, "fetch", "-q", "origin")
    write(repo, "a.txt", "a\n")
    commit_all(repo, "x")
    result = PushEngine(
        lock_dir=tmp_path / "locks", is_protected=protect(["main"])
    ).run(repo)
    assert result.outcome is PushOutcome.PUSHED


# -- split commits ----------------------------------------------------------------
def grouper(root: Path):  # type: ignore[no-untyped-def]
    return lambda paths: group_paths(
        paths, lambda p: p.split("/")[1] if p.count("/") > 1 else None
    )


def messy_changes(repo: Path) -> None:
    write(repo, "src/billing/invoice.py", "def total():\n    return 1\n")
    write(repo, "src/users/user.py", "def name():\n    return 'x'\n")
    write(repo, "README.md", "# Title\n\nText\n")
    write(repo, "pyproject.toml", "[project]\nname='x'\n")


def test_run_all_makes_one_commit_per_group(repo: Path, tmp_path: Path) -> None:
    messy_changes(repo)
    before = count(repo)
    results = engine(tmp_path, grouper_for=grouper).run_all(repo)
    assert [r.outcome for r in results] == [Outcome.COMMITTED] * 4
    assert count(repo) == before + 4
    changed = [
        set(git(repo, "show", "--name-only", "--format=", rev).stdout.split())
        for rev in ("HEAD~3", "HEAD~2", "HEAD~1", "HEAD")
    ]
    assert changed == [
        {"src/billing/invoice.py"},
        {"src/users/user.py"},
        {"README.md"},
        {"pyproject.toml"},
    ]
    assert git(repo, "status", "--porcelain").stdout == ""


def test_run_all_without_grouper_is_a_single_commit(repo: Path, tmp_path: Path) -> None:
    messy_changes(repo)
    before = count(repo)
    results = engine(tmp_path).run_all(repo)
    assert len(results) == 1
    assert count(repo) == before + 1


def test_split_keeps_user_staged_files_out(repo: Path, tmp_path: Path) -> None:
    messy_changes(repo)
    git(repo, "add", "README.md")
    engine(tmp_path, grouper_for=grouper).run_all(repo)
    assert git(repo, "diff", "--cached", "--name-only").stdout.split() == ["README.md"]
    assert count(repo) == 4  # base + billing + users + pyproject


def test_split_stops_at_first_failure_and_loses_nothing(
    repo: Path, tmp_path: Path
) -> None:
    messy_changes(repo)
    write(repo, "src/users/user.py", "KEY = '" + "AK" + "IA" + "ABCDEFGHIJKLMNOP'\n")
    results = engine(tmp_path, grouper_for=grouper).run_all(repo)
    assert results[0].outcome is Outcome.COMMITTED  # billing
    assert results[1].reason is Reason.POSSIBLE_SECRET  # users
    assert len(results) == 2
    status = git(repo, "status", "--porcelain").stdout
    assert "README.md" in status and "pyproject.toml" in status
    assert git(repo, "diff", "--cached", "--name-only").stdout == ""


def test_split_on_protected_branch_commits_nothing(repo: Path, tmp_path: Path) -> None:
    messy_changes(repo)
    results = engine(
        tmp_path, grouper_for=grouper, is_protected=protect(["main"])
    ).run_all(repo)
    assert [r.reason for r in results] == [Reason.PROTECTED_BRANCH]
    assert count(repo) == 1


def test_broken_grouper_falls_back_to_one_commit(repo: Path, tmp_path: Path) -> None:
    messy_changes(repo)

    def broken(root: Path):  # type: ignore[no-untyped-def]
        def inner(paths):  # type: ignore[no-untyped-def]
            raise RuntimeError("x")

        return inner

    assert len(engine(tmp_path, grouper_for=broken).run_all(repo)) == 1
    assert count(repo) == 2


def test_inconsistent_grouping_is_ignored(repo: Path, tmp_path: Path) -> None:
    messy_changes(repo)

    def lossy(root: Path):  # type: ignore[no-untyped-def]
        return lambda paths: [paths[:1], paths[1:2]]

    results = engine(tmp_path, grouper_for=lossy).run_all(repo)
    assert len(results) == 1
    assert git(repo, "status", "--porcelain").stdout == ""


# -- through the service ------------------------------------------------------------
def make(repo: Path, tmp_path: Path, **config: object):  # type: ignore[no-untyped-def]
    from gitgatekeeper.core.service import GitGatekeeperService

    cfg = AppConfig(projects=[ProjectConfig(name="p", path=repo)], **config)  # type: ignore[arg-type]
    return GitGatekeeperService(cfg, state_dir=tmp_path / "state")


def test_service_default_config_protects_main(repo: Path, tmp_path: Path) -> None:
    write(repo, "a.txt", "a\n")
    report = make(repo, tmp_path).process("p")
    assert report.commit.reason is Reason.PROTECTED_BRANCH
    assert count(repo) == 1


def test_service_splits_and_records_every_commit(repo: Path, tmp_path: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feat/x")
    messy_changes(repo)
    service = make(repo, tmp_path)
    report = service.process("p")
    assert len(report.commits) == 4
    assert all(c.outcome is Outcome.COMMITTED for c in report.commits)
    assert count(repo) == 5
    assert len(service._store.recent_commits("p", 10)) == 4  # type: ignore[attr-defined]


def test_service_split_can_be_disabled(repo: Path, tmp_path: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feat/x")
    messy_changes(repo)
    report = make(repo, tmp_path, split_commits=False).process("p")
    assert len(report.commits) == 1
    assert count(repo) == 2


# -- per-project file limit ------------------------------------------------------
def test_limit_can_be_raised_per_repository(repo: Path, tmp_path: Path) -> None:
    for i in range(8):
        write(repo, f"f{i}.txt", f"{i}\n")
    refused = engine(tmp_path, max_files=5).run(repo)
    assert refused.reason is Reason.TOO_MANY_FILES
    allowed = engine(tmp_path, max_files=5, max_files_for=lambda root: 10).run(repo)
    assert allowed.outcome is Outcome.COMMITTED


def test_a_broken_limit_lookup_keeps_the_default_guard(
    repo: Path, tmp_path: Path
) -> None:
    for i in range(8):
        write(repo, f"f{i}.txt", f"{i}\n")

    def broken(root: Path) -> int:
        raise RuntimeError("boom")

    result = engine(tmp_path, max_files=5, max_files_for=broken).run(repo)
    assert result.reason is Reason.TOO_MANY_FILES


def test_service_uses_the_project_limit_and_splits_within_it(
    repo: Path, tmp_path: Path
) -> None:
    git(repo, "checkout", "-q", "-b", "feat/x")
    for i in range(6):
        write(repo, f"src/m{i % 2}/f{i}.py", f"x = {i}\n")
    service = make(repo, tmp_path, max_files_per_commit=3)
    assert service.process("p").commit.reason is Reason.TOO_MANY_FILES
    config = AppConfig(
        projects=[ProjectConfig(name="p", path=repo, max_files_per_commit=10)],
        protected_branches=[],
    )
    from gitgatekeeper.core.service import GitGatekeeperService

    report = GitGatekeeperService(config, state_dir=tmp_path / "s2").process("p")
    assert report.commit.outcome is Outcome.COMMITTED


def test_limit_setting_is_validated() -> None:
    with pytest.raises(ValueError):
        AppConfig(max_files_per_commit=0)
    with pytest.raises(ValueError):
        ProjectConfig(name="x", path=Path("/tmp"), max_files_per_commit=5000)


def test_secret_abort_names_file_and_line_without_the_value(
    repo: Path, tmp_path: Path
) -> None:
    key = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
    write(repo, "src/conf.py", f"a = 1\nb = 2\nkey = '{key}'\n")
    write(repo, "other.txt", "fine\n")
    result = engine(tmp_path).run(repo)
    assert result.reason is Reason.POSSIBLE_SECRET
    assert "src/conf.py:3 (aws-access-key)" in result.detail
    assert key not in result.detail
    assert git(repo, "diff", "--cached", "--name-only").stdout == ""


# -- secret_scan_allow ------------------------------------------------------------
def test_allowed_path_may_hold_password_style_examples(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "README.md", 'curl -d \'{"password":"analytical-engine-1843"}\'\n')
    blocked = engine(tmp_path).run(repo)
    assert blocked.reason is Reason.POSSIBLE_SECRET
    allowed = engine(tmp_path, secret_allow_for=lambda root: ["README.md"]).run(repo)
    assert allowed.outcome is Outcome.COMMITTED


def test_allow_list_never_relaxes_real_token_formats(
    repo: Path, tmp_path: Path
) -> None:
    key = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
    write(repo, "README.md", f"key = '{key}'\n")
    result = engine(tmp_path, secret_allow_for=lambda root: ["README.md"]).run(repo)
    assert result.reason is Reason.POSSIBLE_SECRET
    assert "aws-access-key" in result.detail


def test_allow_list_does_not_cover_other_files(repo: Path, tmp_path: Path) -> None:
    write(repo, "src/conf.py", "password = 'Correct-Horse-Battery-9'\n")
    result = engine(tmp_path, secret_allow_for=lambda root: ["README.md"]).run(repo)
    assert result.reason is Reason.POSSIBLE_SECRET


def test_allow_list_supports_globs_and_directories(repo: Path, tmp_path: Path) -> None:
    write(
        repo,
        "api/Factories/UserFactory.php",
        "const P = 'x'; $password = 'Correct-Horse-Battery-9';\n",
    )
    write(repo, "tests/fixtures/a.py", "password = 'Correct-Horse-Battery-9'\n")
    allow = lambda root: ["api/*/Factories/*.php", "api/Factories/*.php", "tests/"]  # noqa: E731
    result = engine(tmp_path, secret_allow_for=allow).run(repo)
    assert result.outcome is Outcome.COMMITTED


def test_broken_allow_lookup_keeps_the_scan_strict(repo: Path, tmp_path: Path) -> None:
    write(repo, "README.md", "password = 'Correct-Horse-Battery-9'\n")

    def broken(root: Path) -> list[str]:
        raise RuntimeError("boom")

    result = engine(tmp_path, secret_allow_for=broken).run(repo)
    assert result.reason is Reason.POSSIBLE_SECRET


def test_allow_setting_is_validated_and_reaches_the_service(
    repo: Path, tmp_path: Path
) -> None:
    for bad in ("/etc/passwd", "../x", "  "):
        with pytest.raises(ValueError):
            ProjectConfig(name="x", path=Path("/tmp"), secret_scan_allow=[bad])
    git(repo, "checkout", "-q", "-b", "feat/x")
    write(repo, "README.md", "password = 'Correct-Horse-Battery-9'\n")
    from gitgatekeeper.core.service import GitGatekeeperService

    config = AppConfig(
        projects=[ProjectConfig(name="p", path=repo, secret_scan_allow=["README.md"])],
        protected_branches=[],
    )
    report = GitGatekeeperService(config, state_dir=tmp_path / "s").process("p")
    assert report.commit.outcome is Outcome.COMMITTED
