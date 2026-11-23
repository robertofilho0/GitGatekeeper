"""Commits held for approval: engine, storage, recorder, service and CLI."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gitgatekeeper.cli import main as cli
from gitgatekeeper.cli.main import app
from gitgatekeeper.config import AppConfig, ProjectConfig, save_config
from gitgatekeeper.core.commit_engine import (
    Approval,
    CommitEngine,
    CommitResult,
    Outcome,
    Reason,
)
from gitgatekeeper.core.push_engine import PushOutcome
from gitgatekeeper.core.service import GitGatekeeperService, ServiceError, history_path
from gitgatekeeper.intelligence import CommitMessage, CommitType
from gitgatekeeper.logging_setup import reset_logging
from gitgatekeeper.storage import HistoryRecorder, HistoryStore

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write

runner = CliRunner()


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    path = make_repo("proj")
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    git(path, "config", "user.name", "Dev Person")
    git(path, "config", "user.email", "dev@example.com")
    write(path, "base.txt", "base\n")
    commit_all(path, "base")
    return path


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def make_engine(
    tmp_path: Path, *, hold: bool = True, **options: object
) -> CommitEngine:
    if hold:
        options.setdefault("hold_for", lambda root: True)
    return CommitEngine(lock_dir=tmp_path / "locks", **options)  # type: ignore[arg-type]


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def count(repo: Path) -> int:
    return int(git(repo, "rev-list", "--count", "HEAD").stdout)


def staged(repo: Path) -> list[str]:
    out = git(repo, "diff", "--cached", "--name-only", "-z").stdout
    return sorted(p for p in out.split("\0") if p)


def subject(repo: Path) -> str:
    return git(repo, "log", "-1", "--format=%s").stdout.strip()


def approval_of(result: CommitResult) -> Approval:
    assert result.content_digest is not None and result.message is not None
    return Approval(result.content_digest, result.branch, result.message)


def one_file_per_group(root: Path):  # type: ignore[no-untyped-def]
    return lambda paths: [(p,) for p in paths]


# -- engine: holding ------------------------------------------------------------


def test_a_held_cycle_prepares_the_commit_but_changes_nothing(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "feature.py", "x = 1\n")
    before = head(repo)
    result = make_engine(tmp_path).run(repo)
    assert result.outcome is Outcome.HELD
    assert result.files == ("feature.py",)
    assert result.message is not None and result.content_digest
    assert head(repo) == before
    assert staged(repo) == []
    assert (repo / "feature.py").read_text() == "x = 1\n"


def test_the_digest_is_stable_and_follows_the_content(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "feature.py", "x = 1\n")
    engine = make_engine(tmp_path)
    first = engine.run(repo)
    assert engine.run(repo).content_digest == first.content_digest
    write(repo, "feature.py", "x = 2\n")
    assert engine.run(repo).content_digest != first.content_digest


def test_without_a_hold_policy_the_engine_commits(repo: Path, tmp_path: Path) -> None:
    write(repo, "feature.py", "x = 1\n")
    assert make_engine(tmp_path, hold=False).run(repo).outcome is Outcome.COMMITTED


def test_a_policy_that_returns_false_commits(repo: Path, tmp_path: Path) -> None:
    write(repo, "feature.py", "x = 1\n")
    engine = make_engine(tmp_path, hold_for=lambda root: False)
    assert engine.run(repo).outcome is Outcome.COMMITTED


def test_a_broken_policy_holds_instead_of_committing(
    repo: Path, tmp_path: Path
) -> None:
    def broken(root: Path) -> bool:
        raise RuntimeError("boom")

    write(repo, "feature.py", "x = 1\n")
    before = head(repo)
    result = make_engine(tmp_path, hold_for=broken).run(repo)
    assert result.outcome is Outcome.HELD
    assert head(repo) == before


def test_dry_run_wins_over_holding(repo: Path, tmp_path: Path) -> None:
    write(repo, "feature.py", "x = 1\n")
    assert make_engine(tmp_path, dry_run=True).run(repo).outcome is Outcome.DRY_RUN


def test_every_guard_runs_before_a_commit_is_held(repo: Path, tmp_path: Path) -> None:
    write(repo, "conf.py", "password = 'Correct-Horse-Battery-9'\n")
    result = make_engine(tmp_path).run(repo)
    assert result.outcome is Outcome.SKIPPED
    assert result.reason is Reason.POSSIBLE_SECRET


def test_each_group_is_held_and_none_is_committed(repo: Path, tmp_path: Path) -> None:
    write(repo, "a.py", "a = 1\n")
    write(repo, "b.py", "b = 1\n")
    before = head(repo)
    results = make_engine(tmp_path, grouper_for=one_file_per_group).run_all(repo)
    assert [r.outcome for r in results] == [Outcome.HELD, Outcome.HELD]
    assert sorted(f for r in results for f in r.files) == ["a.py", "b.py"]
    assert head(repo) == before
    assert staged(repo) == []


# -- engine: approving -------------------------------------------------------------


def test_approving_commits_exactly_what_was_proposed(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "feature.py", "x = 1\n")
    held = make_engine(tmp_path).run(repo)
    before = count(repo)
    done = make_engine(tmp_path, hold=False).approve(
        repo, held.files, approval_of(held)
    )
    assert done.outcome is Outcome.COMMITTED
    assert count(repo) == before + 1
    assert subject(repo) == held.message.header  # type: ignore[union-attr]
    assert not done.warnings


def test_the_approved_message_is_the_one_that_gets_committed(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "feature.py", "x = 1\n")
    held = make_engine(tmp_path).run(repo)
    chosen = Approval(
        held.content_digest or "",
        held.branch,
        CommitMessage(CommitType.FIX, "the words the user saw"),
    )
    assert make_engine(tmp_path, hold=False).approve(repo, held.files, chosen).committed
    assert subject(repo) == "fix: the words the user saw"


def test_an_engine_that_holds_can_still_approve(repo: Path, tmp_path: Path) -> None:
    write(repo, "feature.py", "x = 1\n")
    engine = make_engine(tmp_path)
    held = engine.run(repo)
    assert engine.approve(repo, held.files, approval_of(held)).committed


def test_approving_leaves_the_users_staged_files_alone(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "mine.txt", "mine\n")
    git(repo, "add", "mine.txt")
    write(repo, "feature.py", "x = 1\n")
    engine = make_engine(tmp_path)
    held = engine.run(repo)
    assert held.files == ("feature.py",)
    assert staged(repo) == ["mine.txt"]
    assert engine.approve(repo, held.files, approval_of(held)).committed
    assert staged(repo) == ["mine.txt"]


def test_approval_is_refused_when_the_content_changed(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "feature.py", "x = 1\n")
    engine = make_engine(tmp_path)
    held = engine.run(repo)
    write(repo, "feature.py", "x = 2\n")
    before = head(repo)
    done = engine.approve(repo, held.files, approval_of(held))
    assert done.outcome is Outcome.SKIPPED
    assert done.reason is Reason.CONCURRENT_CHANGE
    assert head(repo) == before
    assert staged(repo) == []


def test_approval_is_refused_on_another_branch(repo: Path, tmp_path: Path) -> None:
    write(repo, "feature.py", "x = 1\n")
    engine = make_engine(tmp_path)
    held = engine.run(repo)
    git(repo, "checkout", "-q", "-b", "other")
    before = head(repo)
    done = engine.approve(repo, held.files, approval_of(held))
    assert done.reason is Reason.CONCURRENT_CHANGE
    assert "branch changed" in done.detail
    assert head(repo) == before


def test_approval_still_respects_protected_branches(repo: Path, tmp_path: Path) -> None:
    write(repo, "feature.py", "x = 1\n")
    held = make_engine(tmp_path).run(repo)
    strict = make_engine(tmp_path, is_protected=lambda root, branch: branch == "main")
    done = strict.approve(repo, held.files, approval_of(held))
    assert done.reason is Reason.PROTECTED_BRANCH
    assert count(repo) == 1


def test_approval_still_scans_for_secrets(repo: Path, tmp_path: Path) -> None:
    write(repo, "README.md", 'curl -d \'{"password":"analytical-engine-1843"}\'\n')
    lenient = make_engine(tmp_path, secret_allow_for=lambda root: ["README.md"])
    held = lenient.run(repo)
    assert held.outcome is Outcome.HELD
    done = make_engine(tmp_path).approve(repo, held.files, approval_of(held))
    assert done.reason is Reason.POSSIBLE_SECRET
    assert count(repo) == 1
    assert staged(repo) == []


def test_groups_can_be_approved_one_after_the_other(repo: Path, tmp_path: Path) -> None:
    write(repo, "a.py", "a = 1\n")
    write(repo, "b.py", "b = 1\n")
    engine = make_engine(tmp_path, grouper_for=one_file_per_group)
    first, second = engine.run_all(repo)
    assert engine.approve(repo, first.files, approval_of(first)).committed
    # HEAD moved, but the second proposal is about other files: still valid.
    assert engine.approve(repo, second.files, approval_of(second)).committed
    assert count(repo) == 3


def test_approving_something_that_vanished_commits_nothing(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "feature.py", "x = 1\n")
    engine = make_engine(tmp_path)
    held = engine.run(repo)
    (repo / "feature.py").unlink()
    done = engine.approve(repo, held.files, approval_of(held))
    assert done.outcome is Outcome.NOTHING_TO_COMMIT
    assert count(repo) == 1


# -- storage -----------------------------------------------------------------------


def proposal(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "project": "proj",
        "repo": "/r",
        "branch": "main",
        "type": "feat",
        "scope": None,
        "subject": "add thing",
        "body": "",
        "confidence": "high",
        "files": ["b.py", "a.py"],
        "content_digest": "d1",
    }
    base.update(over)
    return base


@pytest.fixture
def store(tmp_path: Path) -> HistoryStore:
    return HistoryStore.open(tmp_path / "h.db")


def test_a_proposal_is_stored_and_listed(store: HistoryStore) -> None:
    new_id = store.add_pending(**proposal())  # type: ignore[arg-type]
    assert new_id is not None
    [item] = store.pending()
    assert item.id == new_id
    assert item.header == "feat: add thing"
    assert item.files == ("a.py", "b.py")
    assert item.status == "pending"


def test_the_same_proposal_is_not_added_twice(store: HistoryStore) -> None:
    assert store.add_pending(**proposal()) is not None  # type: ignore[arg-type]
    assert store.add_pending(**proposal()) is None  # type: ignore[arg-type]
    assert len(store.pending()) == 1


def test_a_rejection_holds_until_the_content_changes(store: HistoryStore) -> None:
    first = store.add_pending(**proposal())  # type: ignore[arg-type]
    assert first is not None
    assert store.decide_pending(first, "rejected")
    assert store.add_pending(**proposal()) is None  # type: ignore[arg-type]
    assert store.pending() == []
    assert store.add_pending(**proposal(content_digest="d2")) is not None  # type: ignore[arg-type]


def test_an_approved_proposal_that_reappears_is_opened_again(
    store: HistoryStore,
) -> None:
    first = store.add_pending(**proposal())  # type: ignore[arg-type]
    assert first is not None
    assert store.decide_pending(first, "approved", commit_oid="abc")
    again = store.add_pending(**proposal(subject="new words"))  # type: ignore[arg-type]
    assert again == first
    [item] = store.pending()
    assert item.subject == "new words"
    assert item.commit_oid is None and item.decided_at is None


def test_only_a_waiting_proposal_can_be_closed(store: HistoryStore) -> None:
    new_id = store.add_pending(**proposal())  # type: ignore[arg-type]
    assert new_id is not None
    assert store.decide_pending(new_id, "rejected")
    assert not store.decide_pending(new_id, "approved")
    assert store.get_pending(new_id).status == "rejected"  # type: ignore[union-attr]
    assert not store.decide_pending(999, "rejected")


def test_closing_with_an_unknown_status_is_refused(store: HistoryStore) -> None:
    new_id = store.add_pending(**proposal())  # type: ignore[arg-type]
    assert new_id is not None
    with pytest.raises(ValueError):
        store.decide_pending(new_id, "pending")


def test_stale_pending_keeps_only_the_listed_digests(store: HistoryStore) -> None:
    keep = store.add_pending(**proposal(content_digest="keep"))  # type: ignore[arg-type]
    drop = store.add_pending(**proposal(content_digest="drop"))  # type: ignore[arg-type]
    other = store.add_pending(**proposal(repo="/other"))  # type: ignore[arg-type]
    assert store.stale_pending("/r", ["keep"]) == 1
    assert store.get_pending(drop).status == "stale"  # type: ignore[union-attr,arg-type]
    assert store.get_pending(keep).status == "pending"  # type: ignore[union-attr,arg-type]
    assert store.get_pending(other).status == "pending"  # type: ignore[union-attr,arg-type]


def test_stale_pending_with_nothing_to_keep_closes_the_repository(
    store: HistoryStore,
) -> None:
    store.add_pending(**proposal(content_digest="a"))  # type: ignore[arg-type]
    store.add_pending(**proposal(content_digest="b"))  # type: ignore[arg-type]
    assert store.stale_pending("/r", []) == 2
    assert store.pending() == []


def test_pending_is_oldest_first_and_filters_by_project(store: HistoryStore) -> None:
    store.add_pending(**proposal(project="one", content_digest="a"))  # type: ignore[arg-type]
    store.add_pending(**proposal(project="two", content_digest="b"))  # type: ignore[arg-type]
    store.add_pending(**proposal(project="one", content_digest="c"))  # type: ignore[arg-type]
    assert [p.content_digest for p in store.pending()] == ["a", "b", "c"]
    assert [p.content_digest for p in store.pending("one")] == ["a", "c"]
    assert store.get_pending(404) is None


def test_an_existing_history_database_gains_the_table_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gitgatekeeper.storage import database as database_module

    path = tmp_path / "old.db"
    monkeypatch.setattr(database_module, "SCHEMA_VERSION", 1)
    old = HistoryStore.open(path)
    old.add_event(project="p", kind="commit", outcome="committed")
    monkeypatch.undo()
    new = HistoryStore.open(path)
    assert len(new.recent_events()) == 1
    assert new.add_pending(**proposal()) is not None  # type: ignore[arg-type]


# -- recorder ----------------------------------------------------------------------


def held_result(digest: str = "d1", files: tuple[str, ...] = ("a.py",)) -> CommitResult:
    return CommitResult(
        Outcome.HELD,
        Path("/r"),
        message=CommitMessage(CommitType.FEAT, "add a"),
        files=files,
        content_digest=digest,
        branch="main",
    )


def test_recording_a_held_commit_stores_it_once_and_logs_an_event(
    store: HistoryStore,
) -> None:
    recorder = HistoryRecorder(store)
    assert recorder.record_held("proj", [held_result()]) == 1
    assert recorder.record_held("proj", [held_result()]) == 0
    assert len(store.pending()) == 1
    held_events = [e for e in store.recent_events() if e.outcome == "held"]
    assert len(held_events) == 1
    assert "feat: add a" in held_events[0].detail


def test_a_new_proposal_closes_the_outdated_one(store: HistoryStore) -> None:
    recorder = HistoryRecorder(store)
    recorder.record_held("proj", [held_result("d1")])
    recorder.record_held("proj", [held_result("d2")])
    assert [p.content_digest for p in store.pending()] == ["d2"]


def test_a_cycle_without_held_results_leaves_proposals_alone(
    store: HistoryStore,
) -> None:
    recorder = HistoryRecorder(store)
    recorder.record_held("proj", [held_result()])
    skipped = CommitResult(Outcome.SKIPPED, Path("/r"), Reason.LOCKED, "busy")
    assert recorder.record_held("proj", [skipped]) == 0
    assert len(store.pending()) == 1


def test_a_clean_repository_closes_its_proposals(store: HistoryStore) -> None:
    recorder = HistoryRecorder(store)
    recorder.record_held("proj", [held_result()])
    recorder.record_clean(Path("/r"))
    assert store.pending() == []


# -- config ------------------------------------------------------------------------


def test_require_approval_defaults_to_off_and_can_be_overridden(tmp_path: Path) -> None:
    quiet = ProjectConfig(name="a", path=tmp_path / "a")
    on = ProjectConfig(name="b", path=tmp_path / "b", require_approval=True)
    off = ProjectConfig(name="c", path=tmp_path / "c", require_approval=False)
    assert AppConfig().require_approval is False
    plain = AppConfig(projects=[quiet, on, off])
    assert [plain.effective_require_approval(p) for p in (quiet, on, off)] == [
        False,
        True,
        False,
    ]
    strict = AppConfig(require_approval=True, projects=[quiet, on, off])
    assert [strict.effective_require_approval(p) for p in (quiet, on, off)] == [
        True,
        True,
        False,
    ]


# -- service -----------------------------------------------------------------------


def make_service(
    repo: Path, state: Path, **project_options: object
) -> GitGatekeeperService:
    config = AppConfig(
        protected_branches=[],
        projects=[ProjectConfig(name="proj", path=repo, **project_options)],  # type: ignore[arg-type]
    )
    return GitGatekeeperService(config, state_dir=state)


def with_remote(repo: Path, tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True
    )
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "-u", "origin", "main")
    return remote


def test_a_project_that_requires_approval_only_proposes(
    repo: Path, state: Path
) -> None:
    service = make_service(repo, state, require_approval=True)
    write(repo, "feature.py", "x = 1\n")
    before = head(repo)
    report = service.process("proj")
    assert report.commit.outcome is Outcome.HELD
    assert head(repo) == before
    [item] = HistoryStore.open(history_path(state)).pending()
    assert item.project == "proj" and item.files == ("feature.py",)


def test_a_repeated_cycle_does_not_propose_again(repo: Path, state: Path) -> None:
    service = make_service(repo, state, require_approval=True)
    write(repo, "feature.py", "x = 1\n")
    service.process("proj")
    service.process("proj")
    store = HistoryStore.open(history_path(state))
    assert len(store.pending()) == 1
    assert len([e for e in store.recent_events() if e.outcome == "held"]) == 1


def test_changed_files_replace_the_old_proposal(repo: Path, state: Path) -> None:
    service = make_service(repo, state, require_approval=True)
    write(repo, "feature.py", "x = 1\n")
    service.process("proj")
    write(repo, "feature.py", "x = 2\n")
    service.process("proj")
    [item] = HistoryStore.open(history_path(state)).pending()
    assert item.id == 2


def test_committing_by_hand_closes_the_proposal(repo: Path, state: Path) -> None:
    service = make_service(repo, state, require_approval=True)
    write(repo, "feature.py", "x = 1\n")
    service.process("proj")
    commit_all(repo, "by hand")
    service.process("proj")
    assert HistoryStore.open(history_path(state)).pending() == []


def test_a_project_can_opt_out_of_a_global_approval(repo: Path, state: Path) -> None:
    config = AppConfig(
        require_approval=True,
        protected_branches=[],
        projects=[ProjectConfig(name="proj", path=repo, require_approval=False)],
    )
    service = GitGatekeeperService(config, state_dir=state)
    write(repo, "feature.py", "x = 1\n")
    assert service.process("proj").commit.outcome is Outcome.COMMITTED


def test_approving_through_the_service_commits_and_records(
    repo: Path, state: Path
) -> None:
    service = make_service(repo, state, require_approval=True)
    write(repo, "feature.py", "x = 1\n")
    service.process("proj")
    result, push = service.approve(1)
    assert result.committed and push is None
    store = HistoryStore.open(history_path(state))
    assert store.get_pending(1).status == "approved"  # type: ignore[union-attr]
    assert store.get_pending(1).commit_oid == head(repo)  # type: ignore[union-attr]
    assert store.recent_commits("proj")[0].oid == head(repo)
    # the same change set can never be committed twice
    with pytest.raises(ServiceError, match="already approved"):
        service.approve(1)


def test_approving_publishes_when_auto_push_is_on(
    repo: Path, state: Path, tmp_path: Path
) -> None:
    remote = with_remote(repo, tmp_path)
    service = make_service(repo, state, require_approval=True, auto_push=True)
    write(repo, "feature.py", "x = 1\n")
    service.process("proj")
    result, push = service.approve(1)
    assert result.committed
    assert push is not None and push.outcome is PushOutcome.PUSHED
    pushed = git(remote, "rev-parse", "main").stdout.strip()
    assert pushed == head(repo)


def test_a_stale_proposal_is_closed_and_nothing_is_committed(
    repo: Path, state: Path
) -> None:
    service = make_service(repo, state, require_approval=True)
    write(repo, "feature.py", "x = 1\n")
    service.process("proj")
    write(repo, "feature.py", "x = 2\n")
    before = head(repo)
    result, _ = service.approve(1)
    assert result.reason is Reason.CONCURRENT_CHANGE
    assert head(repo) == before
    store = HistoryStore.open(history_path(state))
    assert store.get_pending(1).status == "stale"  # type: ignore[union-attr]


def test_a_blocked_approval_stays_open_for_another_try(repo: Path, state: Path) -> None:
    service = make_service(repo, state, require_approval=True)
    write(repo, "feature.py", "x = 1\n")
    service.process("proj")
    (repo / ".git" / "MERGE_HEAD").write_text(head(repo) + "\n")  # a merge is open
    result, _ = service.approve(1)
    assert not result.committed
    assert HistoryStore.open(history_path(state)).get_pending(1).status == "pending"  # type: ignore[union-attr]


def test_unknown_and_disabled_proposals_are_reported(repo: Path, state: Path) -> None:
    service = make_service(repo, state, require_approval=True)
    with pytest.raises(ServiceError, match="no held commit #7"):
        service.approve(7)
    store = HistoryStore.open(history_path(state))
    store.add_pending(**proposal(project="gone", repo=str(repo)))  # type: ignore[arg-type]
    with pytest.raises(ServiceError, match="not enabled"):
        service.approve(1)


# -- command line ------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _cli_wide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.console, "width", 200)
    yield  # type: ignore[misc]
    reset_logging()


@pytest.fixture
def held_repo(repo: Path, state: Path, tmp_path: Path) -> list[str]:
    """A configured project with one proposal waiting; returns the CLI options."""
    config_file = tmp_path / "projects.yaml"
    save_config(
        AppConfig(
            protected_branches=[],
            projects=[ProjectConfig(name="proj", path=repo, require_approval=True)],
        ),
        config_file,
    )
    service = GitGatekeeperService(
        AppConfig(
            protected_branches=[],
            projects=[ProjectConfig(name="proj", path=repo, require_approval=True)],
        ),
        state_dir=state,
    )
    write(repo, "feature.py", "x = 1\n")
    service.process("proj")
    return ["--config", str(config_file), "--state-dir", str(state)]


def test_pending_says_so_when_nothing_waits(state: Path) -> None:
    result = runner.invoke(app, ["pending", "--state-dir", str(state)])
    assert result.exit_code == 0
    assert "Nothing is waiting" in result.output


def test_pending_lists_what_waits(held_repo: list[str], state: Path) -> None:
    result = runner.invoke(app, ["pending", "--files", "--state-dir", str(state)])
    assert result.exit_code == 0
    assert "feature.py" in result.output
    assert "gitgatekeeper approve" in result.output


def test_status_mentions_waiting_commits(held_repo: list[str]) -> None:
    result = runner.invoke(app, ["status", *held_repo])
    assert result.exit_code == 0
    assert "1 commit(s) waiting for approval" in result.output


def test_approve_needs_an_id_or_all(held_repo: list[str]) -> None:
    result = runner.invoke(app, ["approve", *held_repo])
    assert result.exit_code == 1
    assert "--all" in result.output
    both = runner.invoke(app, ["approve", "1", "--all", *held_repo])
    assert both.exit_code == 1


def test_approve_commits_and_reports(held_repo: list[str], repo: Path) -> None:
    before = count(repo)
    result = runner.invoke(app, ["approve", "1", *held_repo])
    assert result.exit_code == 0, result.output
    assert "#1 committed" in result.output
    assert count(repo) == before + 1
    again = runner.invoke(app, ["approve", "1", *held_repo])
    assert again.exit_code == 1
    assert "already approved" in again.output


def test_approve_all_commits_every_proposal(held_repo: list[str], repo: Path) -> None:
    result = runner.invoke(app, ["approve", "--all", *held_repo])
    assert result.exit_code == 0, result.output
    assert subject(repo).endswith("feature")


def test_approve_all_with_nothing_waiting_is_quiet(
    repo: Path, state: Path, tmp_path: Path
) -> None:
    config_file = tmp_path / "projects.yaml"
    save_config(
        AppConfig(projects=[ProjectConfig(name="proj", path=repo)]), config_file
    )
    result = runner.invoke(
        app,
        ["approve", "--all", "--config", str(config_file), "--state-dir", str(state)],
    )
    assert result.exit_code == 0
    assert "Nothing is waiting" in result.output


def test_approve_reports_a_stale_proposal(held_repo: list[str], repo: Path) -> None:
    write(repo, "feature.py", "x = 99\n")
    before = head(repo)
    result = runner.invoke(app, ["approve", "1", *held_repo])
    assert result.exit_code == 1
    assert "not committed" in result.output
    assert head(repo) == before


def test_reject_discards_without_touching_files(
    held_repo: list[str], repo: Path, state: Path
) -> None:
    before = head(repo)
    result = runner.invoke(app, ["reject", "1", "--state-dir", str(state)])
    assert result.exit_code == 0
    assert "#1 rejected" in result.output
    assert head(repo) == before
    assert (repo / "feature.py").read_text() == "x = 1\n"
    listing = runner.invoke(app, ["pending", "--state-dir", str(state)])
    assert "Nothing is waiting" in listing.output


def test_reject_all_and_unknown_ids(held_repo: list[str], state: Path) -> None:
    unknown = runner.invoke(app, ["reject", "42", "--state-dir", str(state)])
    assert unknown.exit_code == 1
    everything = runner.invoke(app, ["reject", "--all", "--state-dir", str(state)])
    assert everything.exit_code == 0
    twice = runner.invoke(app, ["reject", "1", "--state-dir", str(state)])
    assert twice.exit_code == 1
    assert "rejected" in twice.output


def test_a_rejected_change_is_not_proposed_again(
    held_repo: list[str], repo: Path, state: Path
) -> None:
    runner.invoke(app, ["reject", "1", "--state-dir", str(state)])
    service = GitGatekeeperService(
        AppConfig(
            protected_branches=[],
            projects=[ProjectConfig(name="proj", path=repo, require_approval=True)],
        ),
        state_dir=state,
    )
    service.process("proj")
    assert HistoryStore.open(history_path(state)).pending() == []
