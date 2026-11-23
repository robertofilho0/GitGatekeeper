"""Push Engine against real repositories and local bare remotes."""

from __future__ import annotations

import logging
import os
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from gitgatekeeper.core.locking import RepositoryLock
from gitgatekeeper.core.push_engine import (
    PushEngine,
    PushOutcome,
    PushReason,
    PushResult,
    classify_failure,
    redact,
)

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write

Pair = tuple[Path, Path]  # (work repository, bare remote)
EngineFactory = Callable[..., PushEngine]


@pytest.fixture
def pair(make_repo: RepoFactory, tmp_path: Path) -> Pair:
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True
    )
    repo = make_repo("work")
    git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    git(repo, "config", "user.name", "Dev Person")
    git(repo, "config", "user.email", "dev@example.com")
    write(repo, "base.txt", "base\n")
    commit_all(repo, "base")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "-u", "origin", "main")
    return repo, remote


@pytest.fixture
def engine(tmp_path: Path) -> EngineFactory:
    def make(**options: Any) -> PushEngine:
        return PushEngine(lock_dir=tmp_path / "locks", **options)

    return make


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def remote_ref(remote: Path, ref: str = "refs/heads/main") -> str | None:
    result = subprocess.run(
        ["git", "--git-dir", str(remote), "rev-parse", "--verify", "-q", ref],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() or None


def new_commit(repo: Path, name: str = "work.txt", text: str = "x\n") -> str:
    write(repo, name, text)
    commit_all(repo, f"add {name}")
    return head(repo)


def competing_commit(remote: Path, tmp_path: Path, name: str = "theirs.txt") -> str:
    """Someone else pushes to the remote, behind the work repository's back."""
    other = tmp_path / f"other-{name}"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    git(other, "config", "user.name", "Other")
    git(other, "config", "user.email", "o@example.com")
    write(other, name, "theirs\n")
    commit_all(other, "theirs")
    git(other, "push", "-q", "origin", "HEAD:main")
    return head(other)


def install_hook(repo: Path, name: str, script: str) -> None:
    hook = repo / ".git" / "hooks" / name
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n" + script)
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)


def assert_untouched_locally(repo: Path, before_head: str) -> None:
    assert head(repo) == before_head


# -- success --------------------------------------------------------------------
def test_pushes_all_commits_ahead(pair: Pair, engine: EngineFactory) -> None:
    repo, remote = pair
    first = new_commit(repo, "one.txt")
    second = new_commit(repo, "two.txt")

    result = engine().run(repo)

    assert result.outcome is PushOutcome.PUSHED and result.pushed, result.detail
    assert (result.branch, result.remote, result.remote_ref) == (
        "main",
        "origin",
        "refs/heads/main",
    )
    assert result.head == second and result.commits == (second, first)
    assert not result.warnings
    assert remote_ref(remote) == second
    assert git(repo, "rev-parse", "main@{u}").stdout.strip() == second


def test_nothing_to_push_when_in_sync(pair: Pair, engine: EngineFactory) -> None:
    repo, remote = pair
    before = remote_ref(remote)
    result = engine().run(repo)
    assert result.outcome is PushOutcome.NOTHING_TO_PUSH
    assert remote_ref(remote) == before


def test_second_push_does_nothing(pair: Pair, engine: EngineFactory) -> None:
    repo, _ = pair
    new_commit(repo)
    assert engine().run(repo).pushed
    assert engine().run(repo).outcome is PushOutcome.NOTHING_TO_PUSH


def test_repository_without_commits(
    make_repo: RepoFactory, engine: EngineFactory
) -> None:
    result = engine().run(make_repo("fresh"))
    assert result.outcome is PushOutcome.NOTHING_TO_PUSH


def test_behind_only_is_nothing_to_push(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, remote = pair
    competing_commit(remote, tmp_path)
    git(repo, "fetch", "-q")
    result = engine().run(repo)
    assert result.outcome is PushOutcome.NOTHING_TO_PUSH


def test_pushes_to_the_configured_upstream_branch_name(
    pair: Pair, engine: EngineFactory
) -> None:
    repo, remote = pair
    git(repo, "push", "-q", "origin", "main:other")
    git(repo, "fetch", "-q")
    git(repo, "branch", "-q", "--set-upstream-to=origin/other", "main")
    main_before = remote_ref(remote)
    tip = new_commit(repo)

    result = engine().run(repo)

    assert result.pushed and result.remote_ref == "refs/heads/other"
    assert remote_ref(remote, "refs/heads/other") == tip
    assert remote_ref(remote) == main_before


def test_only_the_current_branch_is_pushed(pair: Pair, engine: EngineFactory) -> None:
    repo, remote = pair
    git(repo, "push", "-q", "origin", "main:feature")
    git(repo, "checkout", "-q", "-b", "feature")
    git(repo, "branch", "-q", "--set-upstream-to=origin/feature", "feature")
    feature_tip = new_commit(repo, "feature.txt")
    git(repo, "checkout", "-q", "main")
    git(repo, "config", "push.default", "matching")  # plain `git push` would send both
    main_tip = new_commit(repo, "main.txt")

    result = engine().run(repo)

    assert result.pushed
    assert remote_ref(remote) == main_tip
    assert remote_ref(remote, "refs/heads/feature") != feature_tip


def test_tags_are_not_pushed_along(pair: Pair, engine: EngineFactory) -> None:
    repo, remote = pair
    git(repo, "config", "push.followTags", "true")
    new_commit(repo)
    git(repo, "tag", "-a", "v1", "-m", "release")
    assert engine().run(repo).pushed
    assert remote_ref(remote, "refs/tags/v1") is None


def test_pushes_the_checked_commit_even_if_head_moves_meanwhile(
    pair: Pair, engine: EngineFactory
) -> None:
    repo, remote = pair
    checked = new_commit(repo)
    install_hook(repo, "pre-push", "git commit -q --allow-empty -m 'raced in'\n")

    result = engine().run(repo)

    assert result.pushed and result.head == checked
    assert remote_ref(remote) == checked
    assert head(repo) != checked  # the extra commit stayed local


def add_submodule(repo: Path, tmp_path: Path) -> tuple[Path, Path]:
    """Give ``repo`` a published submodule; return (submodule worktree, its remote)."""
    sub_remote = tmp_path / "sub.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(sub_remote)], check=True
    )
    seed = tmp_path / "sub-seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    write(seed, "lib.txt", "lib\n")
    commit_all(seed, "lib")
    git(seed, "push", "-q", str(sub_remote), "main")
    git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(sub_remote),
        "libs/sub",
    )
    commit_all(repo, "add submodule")
    git(repo, "push", "-q")
    sub = repo / "libs" / "sub"
    git(sub, "config", "user.name", "Dev")
    git(sub, "config", "user.email", "d@example.com")
    return sub, sub_remote


def test_submodule_work_is_never_published_along(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, remote = pair
    sub, sub_remote = add_submodule(repo, tmp_path)
    write(sub, "private-work.txt", "not ready\n")
    commit_all(sub, "unpublished submodule work")
    git(repo, "add", "libs/sub")
    git(repo, "commit", "-qm", "bump submodule")
    git(repo, "config", "push.recurseSubmodules", "on-demand")  # the user's setting
    parent_before, sub_before = remote_ref(remote), remote_ref(sub_remote)

    result = engine().run(repo)

    assert (result.outcome, result.reason) == (
        PushOutcome.FAILED,
        PushReason.UNPUBLISHED_SUBMODULE,
    )
    assert remote_ref(sub_remote) == sub_before  # the submodule was not pushed
    assert remote_ref(remote) == parent_before  # and the parent was not either


def test_repository_with_a_published_submodule_pushes_normally(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, remote = pair
    add_submodule(repo, tmp_path)
    tip = new_commit(repo)
    assert engine().run(repo).pushed
    assert remote_ref(remote) == tip


# -- never force --
def test_non_fast_forward_is_rejected_and_nothing_is_overwritten(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, remote = pair
    theirs = competing_commit(remote, tmp_path)
    mine = new_commit(repo)  # no fetch: the stale tracking ref says "ahead 1"

    result = engine().run(repo)

    assert (result.outcome, result.reason) == (PushOutcome.FAILED, PushReason.REJECTED)
    assert remote_ref(remote) == theirs
    assert_untouched_locally(repo, mine)


def test_a_configured_forced_refspec_cannot_force_the_push(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, remote = pair
    git(repo, "config", "remote.origin.push", "+refs/heads/*:refs/heads/*")
    git(repo, "config", "push.default", "matching")
    theirs = competing_commit(remote, tmp_path)
    mine = new_commit(repo)

    result = engine().run(repo)

    assert result.reason is PushReason.REJECTED
    assert remote_ref(remote) == theirs
    assert_untouched_locally(repo, mine)


def test_known_divergence_is_skipped_without_contacting_the_remote(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, remote = pair
    theirs = competing_commit(remote, tmp_path)
    git(repo, "fetch", "-q")
    mine = new_commit(repo)

    result = engine().run(repo)

    assert (result.outcome, result.reason) == (PushOutcome.SKIPPED, PushReason.BEHIND)
    assert remote_ref(remote) == theirs
    assert_untouched_locally(repo, mine)


# -- preconditions --
def test_branch_without_upstream_is_skipped_and_none_is_created(
    pair: Pair, engine: EngineFactory
) -> None:
    repo, remote = pair
    git(repo, "checkout", "-q", "-b", "topic")
    new_commit(repo)
    config_before = (repo / ".git" / "config").read_bytes()

    result = engine().run(repo)

    assert (result.outcome, result.reason) == (
        PushOutcome.SKIPPED,
        PushReason.NO_UPSTREAM,
    )
    assert remote_ref(remote, "refs/heads/topic") is None
    assert (repo / ".git" / "config").read_bytes() == config_before


def test_local_branch_as_upstream_is_not_a_remote(
    pair: Pair, engine: EngineFactory
) -> None:
    repo, _ = pair
    git(repo, "checkout", "-q", "-b", "topic", "main")
    git(repo, "branch", "-q", "--set-upstream-to=main", "topic")
    new_commit(repo)
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (
        PushOutcome.SKIPPED,
        PushReason.NO_UPSTREAM,
    )


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"])
def test_operation_in_progress(pair: Pair, engine: EngineFactory, marker: str) -> None:
    repo, remote = pair
    before = remote_ref(remote)
    new_commit(repo)
    (repo / ".git" / marker).write_text(head(repo) + "\n")
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (PushOutcome.SKIPPED, PushReason.BLOCKED)
    assert remote_ref(remote) == before


def test_rebase_in_progress(pair: Pair, engine: EngineFactory) -> None:
    repo, _ = pair
    new_commit(repo)
    (repo / ".git" / "rebase-merge").mkdir()
    assert engine().run(repo).reason is PushReason.BLOCKED


def test_detached_head(pair: Pair, engine: EngineFactory) -> None:
    repo, remote = pair
    before = remote_ref(remote)
    new_commit(repo)
    git(repo, "checkout", "-q", "--detach")
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (PushOutcome.SKIPPED, PushReason.BLOCKED)
    assert remote_ref(remote) == before


def test_a_stuck_index_lock_does_not_stop_a_push(
    pair: Pair, engine: EngineFactory
) -> None:
    repo, remote = pair
    tip = new_commit(repo)
    (repo / ".git" / "index.lock").write_text("")
    assert engine().run(repo).pushed
    assert remote_ref(remote) == tip
    assert (repo / ".git" / "index.lock").exists()


def test_not_a_repository(tmp_path: Path, engine: EngineFactory) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = engine().run(plain)
    assert (result.outcome, result.reason) == (
        PushOutcome.FAILED,
        PushReason.GIT_FAILED,
    )


def test_timeout_must_be_positive(engine: EngineFactory) -> None:
    with pytest.raises(ValueError):
        engine(timeout=0)


# -- which commits may leave the machine --
def test_foreign_commits_are_never_published(pair: Pair, engine: EngineFactory) -> None:
    repo, remote = pair
    before = remote_ref(remote)
    mine = new_commit(repo, "gitgatekeeper.txt")
    users = new_commit(repo, "users-wip.txt")
    seen: list[str] = []

    def owns(oid: str) -> bool:
        seen.append(oid)
        return oid == mine

    result = engine(owns_commit=owns).run(repo)

    assert (result.outcome, result.reason) == (
        PushOutcome.SKIPPED,
        PushReason.FOREIGN_COMMITS,
    )
    assert users[:12] in result.detail
    assert set(seen) == {mine, users}
    assert remote_ref(remote) == before


def test_owned_commits_are_pushed(pair: Pair, engine: EngineFactory) -> None:
    repo, remote = pair
    one, two = new_commit(repo, "a.txt"), new_commit(repo, "b.txt")
    result = engine(owns_commit=lambda oid: oid in {one, two}).run(repo)
    assert result.pushed and remote_ref(remote) == two


# -- locking --
def test_push_in_progress_elsewhere(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, remote = pair
    before = remote_ref(remote)
    new_commit(repo)
    with RepositoryLock(tmp_path / "locks", repo, purpose="push"):
        result = engine().run(repo)
    assert (result.outcome, result.reason) == (PushOutcome.SKIPPED, PushReason.LOCKED)
    assert remote_ref(remote) == before


def test_a_commit_in_progress_does_not_block_a_push(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, remote = pair
    tip = new_commit(repo)
    with RepositoryLock(tmp_path / "locks", repo):  # the commit engine's lock
        assert engine().run(repo).pushed
    assert remote_ref(remote) == tip


# -- failures --
def test_unreachable_remote_keeps_local_work(pair: Pair, engine: EngineFactory) -> None:
    repo, _ = pair
    git(repo, "remote", "set-url", "origin", "http://127.0.0.1:9/none.git")
    mine = new_commit(repo)
    snapshot = git(repo, "status", "--porcelain").stdout

    result = engine().run(repo)

    assert (result.outcome, result.reason) == (PushOutcome.FAILED, PushReason.NETWORK)
    assert_untouched_locally(repo, mine)
    assert git(repo, "status", "--porcelain").stdout == snapshot
    assert not result.commits  # nothing was published


def test_credentials_in_the_remote_url_never_reach_results_or_logs(
    pair: Pair, engine: EngineFactory, caplog: pytest.LogCaptureFixture
) -> None:
    repo, _ = pair
    git(
        repo,
        "remote",
        "set-url",
        "origin",
        "http://alice:s3cr3t-token@127.0.0.1:9/x.git",
    )
    new_commit(repo)
    with caplog.at_level(logging.DEBUG):
        result = engine().run(repo)
    assert result.outcome is PushOutcome.FAILED
    assert "s3cr3t-token" not in repr(result)
    assert "s3cr3t-token" not in caplog.text


def test_missing_remote_repository(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, _ = pair
    git(repo, "remote", "set-url", "origin", str(tmp_path / "does-not-exist.git"))
    mine = new_commit(repo)
    result = engine().run(repo)
    assert result.outcome is PushOutcome.FAILED
    assert_untouched_locally(repo, mine)


def test_rejecting_pre_push_hook(pair: Pair, engine: EngineFactory) -> None:
    repo, remote = pair
    before = remote_ref(remote)
    mine = new_commit(repo)
    install_hook(repo, "pre-push", "echo 'tests must pass first' >&2\nexit 1\n")
    result = engine().run(repo)
    assert result.outcome is PushOutcome.FAILED
    assert remote_ref(remote) == before
    assert_untouched_locally(repo, mine)


def test_timeout_kills_everything_git_started(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, remote = pair
    before = remote_ref(remote)
    mine = new_commit(repo)
    pidfile = tmp_path / "hook.pid"
    install_hook(repo, "pre-push", f"echo $$ > '{pidfile}'\nexec sleep 60\n")

    started = time.monotonic()
    result = engine(timeout=1.5).run(repo)

    assert (result.outcome, result.reason) == (PushOutcome.FAILED, PushReason.TIMEOUT)
    assert time.monotonic() - started < 20
    assert remote_ref(remote) == before
    assert_untouched_locally(repo, mine)
    pid = int(pidfile.read_text())
    for _ in range(50):
        if not Path(f"/proc/{pid}").exists():
            break
        time.sleep(0.1)
    assert not Path(f"/proc/{pid}").exists(), "the hook was left running"


# -- isolation from the user's session and settings --
def test_push_runs_without_a_controlling_terminal(
    pair: Pair, engine: EngineFactory, tmp_path: Path
) -> None:
    repo, _ = pair
    new_commit(repo)
    record = tmp_path / "session"
    install_hook(repo, "pre-push", f"awk '{{print $6}}' /proc/$$/stat > '{record}'\n")
    assert engine().run(repo).pushed
    assert int(record.read_text()) != os.getsid(0)


def test_askpass_helpers_are_disabled(
    pair: Pair, engine: EngineFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_ASKPASS", "/usr/bin/some-gui-prompt")
    monkeypatch.setenv("SSH_ASKPASS", "/usr/bin/some-gui-prompt")
    repo, _ = pair
    new_commit(repo)
    record = tmp_path / "env"
    install_hook(
        repo,
        "pre-push",
        'echo "[$GIT_ASKPASS][$SSH_ASKPASS]'
        '[$SSH_ASKPASS_REQUIRE][$GIT_TERMINAL_PROMPT]"'
        f" > '{record}'\n",
    )
    assert engine().run(repo).pushed
    assert record.read_text().strip() == "[][][never][0]"


def test_configuration_is_never_modified(pair: Pair, engine: EngineFactory) -> None:
    repo, _ = pair
    new_commit(repo)
    before = (repo / ".git" / "config").read_bytes()
    assert engine().run(repo).pushed
    assert (repo / ".git" / "config").read_bytes() == before


def test_working_tree_and_index_are_untouched(
    pair: Pair, engine: EngineFactory
) -> None:
    repo, _ = pair
    new_commit(repo)
    write(repo, "wip.py", "wip\n")
    write(repo, "staged.py", "staged\n")
    git(repo, "add", "staged.py")
    write(repo, "base.txt", "edited\n")
    status = git(repo, "status", "--porcelain").stdout
    assert engine().run(repo).pushed
    assert git(repo, "status", "--porcelain").stdout == status


# -- helpers --
@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("git@host: Permission denied (publickey).", PushReason.AUTH_FAILED),
        ("fatal: Authentication failed for 'https://x/y.git'", PushReason.AUTH_FAILED),
        (
            "fatal: could not read Username for 'https://x': terminal prompts disabled",
            PushReason.AUTH_FAILED,
        ),
        ("Host key verification failed.", PushReason.AUTH_FAILED),
        (
            "fatal: unable to access 'https://x/': Could not resolve host: x",
            PushReason.NETWORK,
        ),
        ("ssh: connect to host x port 22: Connection refused", PushReason.NETWORK),
        ("! [rejected] main -> main (non-fast-forward)", PushReason.REJECTED),
        ("remote: error: GH006: Protected branch update failed", PushReason.REJECTED),
        ("error: failed to push some refs to 'x'", PushReason.REJECTED),
        (
            "The following submodule paths contain changes that can\nnot be found "
            "on any remote\nfatal: the remote end hung up unexpectedly",
            PushReason.UNPUBLISHED_SUBMODULE,
        ),
        ("fatal: something unexpected", PushReason.GIT_FAILED),
        ("", PushReason.GIT_FAILED),
    ],
)
def test_classify_failure(text: str, reason: PushReason) -> None:
    assert classify_failure(text) is reason


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://user:tok3n@github.com/o/r.git", "https://***@github.com/o/r.git"),
        ("ssh://git:pw@host/x", "ssh://***@host/x"),
        (
            "fatal: unable to access 'https://bob:p%40ss@h/x/'",
            "fatal: unable to access 'https://***@h/x/'",
        ),
        ("git@github.com:o/r.git", "git@github.com:o/r.git"),
        ("no urls here", "no urls here"),
    ],
)
def test_redact(raw: str, expected: str) -> None:
    assert redact(raw) == expected


def test_redact_shortens_long_output() -> None:
    assert len(redact("x" * 5000)) <= 504


def test_result_helpers() -> None:
    result = PushResult(PushOutcome.PUSHED, Path("/r"))
    assert result.pushed
    with pytest.raises(AttributeError):
        result.outcome = PushOutcome.FAILED  # type: ignore[misc]
