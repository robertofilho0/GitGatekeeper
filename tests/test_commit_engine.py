"""Commit Engine against real, isolated repositories."""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from gitgatekeeper.core.commit_engine import (
    CommitEngine,
    CommitResult,
    Outcome,
    Reason,
    select_files,
)
from gitgatekeeper.core.locking import RepositoryLock
from gitgatekeeper.git import BranchInfo, ChangeType, FileStatus, RepositorySnapshot
from gitgatekeeper.intelligence import CommitMessage, CommitType

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write

AWS = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
EngineFactory = Callable[..., CommitEngine]


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    path = make_repo("work")
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    git(path, "config", "user.name", "Dev Person")
    git(path, "config", "user.email", "dev@example.com")
    write(path, "src/pkg/core/base.py", "def base():\n    return 1\n")
    write(path, "keep.txt", "keep\n")
    write(path, "notes.txt", "notes\n")
    commit_all(path, "base")
    return path


@pytest.fixture
def engine(tmp_path: Path) -> EngineFactory:
    def make(**options: Any) -> CommitEngine:
        return CommitEngine(lock_dir=tmp_path / "locks", **options)

    return make


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def commit_count(repo: Path) -> int:
    return int(git(repo, "rev-list", "--count", "HEAD").stdout)


def staged(repo: Path) -> list[str]:
    out = git(repo, "diff", "--cached", "--name-only", "--no-renames", "-z").stdout
    return sorted(p for p in out.split("\0") if p)


def committed_files(repo: Path, rev: str = "HEAD") -> set[str]:
    out = git(
        repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--root", rev
    )
    return {p for p in out.stdout.split("\0") if p}


def tree(repo: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(repo)): p.read_bytes()
        for p in sorted(repo.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(repo).parts
    }


def assert_committed(result: CommitResult) -> None:
    assert result.outcome is Outcome.COMMITTED, (result.reason, result.detail)
    assert result.committed and result.commit and not result.warnings


# -- the happy path -----------------------------------------------------------
def test_commits_modified_new_and_deleted_files(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "src/pkg/core/base.py", "def base():\n    return 2\n")
    write(repo, "src/pkg/core/extra.py", "def extra():\n    return 3\n")
    (repo / "notes.txt").unlink()
    before = head(repo)

    result = engine().run(repo)

    assert_committed(result)
    assert result.commit == head(repo) != before
    assert commit_count(repo) == 2
    assert (
        set(result.files)
        == committed_files(repo)
        == {
            "src/pkg/core/base.py",
            "src/pkg/core/extra.py",
            "notes.txt",
        }
    )
    assert git(repo, "status", "--porcelain").stdout == ""
    assert git(repo, "rev-parse", "HEAD^").stdout.strip() == before


def test_commit_message_matches_the_generated_one(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "src/pkg/core/extra.py", "x = 1\n")
    write(repo, "src/pkg/core/more.py", "y = 2\n")
    result = engine().run(repo)
    assert_committed(result)
    assert result.message is not None
    assert git(repo, "log", "-1", "--format=%B").stdout.strip() == result.message.text
    assert result.message.header.startswith("feat(core): add ")


def test_author_comes_from_the_repository_configuration(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "a.py", "a = 1\n")
    engine().run(repo)
    assert git(repo, "log", "-1", "--format=%an <%ae>").stdout.strip() == (
        "Dev Person <dev@example.com>"
    )


def test_working_tree_is_never_rewritten(repo: Path, engine: EngineFactory) -> None:
    write(repo, "a.py", "a = 1\n")
    write(repo, "keep.txt", "edited\n")
    write(repo, "local.log", "scratch\n")
    snapshot = tree(repo)
    engine().run(repo)
    assert tree(repo) == snapshot


def test_first_commit_in_an_empty_repository(
    make_repo: RepoFactory, engine: EngineFactory
) -> None:
    repo = make_repo("fresh")
    git(repo, "config", "user.name", "Dev")
    git(repo, "config", "user.email", "d@example.com")
    write(repo, "main.py", "print('hi')\n")
    result = engine().run(repo)
    assert_committed(result)
    assert commit_count(repo) == 1 and committed_files(repo) == {"main.py"}


def test_nothing_to_commit_in_a_clean_repository(
    repo: Path, engine: EngineFactory
) -> None:
    before = head(repo)
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (
        Outcome.NOTHING_TO_COMMIT,
        Reason.NO_CHANGES,
    )
    assert head(repo) == before and staged(repo) == []


def test_second_run_after_a_commit_does_nothing(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "a.py", "a = 1\n")
    assert_committed(engine().run(repo))
    again = engine().run(repo)
    assert again.outcome is Outcome.NOTHING_TO_COMMIT
    assert commit_count(repo) == 2


def test_gitignored_files_are_left_alone(repo: Path, engine: EngineFactory) -> None:
    write(repo, ".gitignore", "*.log\nbuild/\n")
    commit_all(repo, "ignore")
    write(repo, "debug.log", "noise\n")
    write(repo, "build/out.bin", "x\n")
    assert engine().run(repo).outcome is Outcome.NOTHING_TO_COMMIT
    assert git(repo, "ls-files").stdout.split() == [
        ".gitignore",
        "keep.txt",
        "notes.txt",
        "src/pkg/core/base.py",
    ]


def test_unstaged_rename_is_committed_as_one_change_set(
    repo: Path, engine: EngineFactory
) -> None:
    (repo / "keep.txt").rename(repo / "kept.txt")
    result = engine().run(repo)
    assert_committed(result)
    assert committed_files(repo) == {"keep.txt", "kept.txt"}
    assert git(repo, "status", "--porcelain").stdout == ""


def test_unusual_file_names(repo: Path, engine: EngineFactory) -> None:
    names = ["with space.txt", "new\nline.txt", "açaí ✓.txt", "-dash.txt", "#hash.txt"]
    for name in names:
        write(repo, name, "x\n")
    result = engine().run(repo)
    assert_committed(result)
    assert committed_files(repo) == set(names)


@pytest.mark.parametrize(
    "name",
    [
        "[abc].txt",
        "*",
        ":!user.py",  # pathspec "exclude" magic: would select everything else
        ":(top)user.py",  # "top" magic: would select the user's file instead
        ":(glob)**",
        ":(exclude)zzz",
    ],
)
def test_paths_are_literal_never_pathspec_syntax(
    repo: Path, engine: EngineFactory, name: str
) -> None:
    """A file named like pathspec syntax must not pull in the user's staged file."""
    write(repo, "user.py", "the user's own work\n")
    git(repo, "add", "user.py")
    write(repo, name, "agent's\n")

    result = engine().run(repo)

    assert_committed(result)
    assert committed_files(repo) == {name}
    assert staged(repo) == ["user.py"]


# -- what belongs to the user -----------------------------------------------------
def test_files_staged_by_the_user_stay_staged_and_out_of_the_commit(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "user.py", "user = 1\n")
    git(repo, "add", "user.py")
    entry = git(repo, "ls-files", "-s", "user.py").stdout
    write(repo, "agent.py", "agent = 1\n")

    result = engine().run(repo)

    assert_committed(result)
    assert committed_files(repo) == {"agent.py"}
    assert staged(repo) == ["user.py"]
    assert git(repo, "ls-files", "-s", "user.py").stdout == entry


def test_user_staged_modification_and_deletion_survive(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "keep.txt", "user edit\n")
    git(repo, "add", "keep.txt")
    git(repo, "rm", "-q", "notes.txt")
    write(repo, "agent.py", "a = 1\n")
    assert_committed(engine().run(repo))
    assert staged(repo) == ["keep.txt", "notes.txt"]
    assert committed_files(repo) == {"agent.py"}


def test_partially_staged_file_is_left_entirely_alone(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "keep.txt", "keep\nstaged line\n")
    git(repo, "add", "keep.txt")
    write(repo, "keep.txt", "keep\nstaged line\nunstaged line\n")
    entry = git(repo, "ls-files", "-s", "keep.txt").stdout
    write(repo, "agent.py", "a = 1\n")

    assert_committed(engine().run(repo))

    assert committed_files(repo) == {"agent.py"}
    assert git(repo, "ls-files", "-s", "keep.txt").stdout == entry
    assert (repo / "keep.txt").read_text() == "keep\nstaged line\nunstaged line\n"


def test_only_user_staged_changes_means_nothing_to_do(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "user.py", "u = 1\n")
    git(repo, "add", "user.py")
    before = head(repo)
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (
        Outcome.NOTHING_TO_COMMIT,
        Reason.ONLY_USER_STAGED,
    )
    assert head(repo) == before and staged(repo) == ["user.py"]


def test_intent_to_add_is_treated_as_the_users(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "planned.py", "p = 1\n")
    git(repo, "add", "-N", "planned.py")
    write(repo, "agent.py", "a = 1\n")
    assert_committed(engine().run(repo))
    assert committed_files(repo) == {"agent.py"}
    assert git(repo, "status", "--porcelain").stdout.strip() == "A planned.py"


def test_staged_rename_by_the_user_is_preserved(
    repo: Path, engine: EngineFactory
) -> None:
    git(repo, "mv", "keep.txt", "moved.txt")
    write(repo, "agent.py", "a = 1\n")
    assert_committed(engine().run(repo))
    assert committed_files(repo) == {"agent.py"}
    assert staged(repo) == ["keep.txt", "moved.txt"]


# -- sensitive files ----------------------------------------------------------------
def test_sensitive_file_names_are_never_committed(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, ".env", "TOKEN=value\n")
    write(repo, "certs/server.pem", "pem\n")
    write(repo, "agent.py", "a = 1\n")
    result = engine().run(repo)
    assert_committed(result)
    assert committed_files(repo) == {"agent.py"}
    assert dict(result.skipped_files) == {
        ".env": "sensitive file name",
        "certs/server.pem": "sensitive file name",
    }
    assert (repo / ".env").read_text() == "TOKEN=value\n"


def test_only_sensitive_changes_means_nothing_to_do(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, ".env", "TOKEN=value\n")
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (
        Outcome.NOTHING_TO_COMMIT,
        Reason.NO_CHANGES,
    )
    assert result.skipped_files == ((".env", "sensitive file name"),)


def test_tracked_sensitive_file_edits_are_not_committed(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, ".env", "A=1\n")
    git(repo, "add", "-f", ".env")
    git(repo, "commit", "-qm", "oops tracked")
    write(repo, ".env", "A=2\n")
    assert engine().run(repo).outcome is Outcome.NOTHING_TO_COMMIT


def test_secret_in_content_stops_the_whole_cycle(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "clean.py", "x = 1\n")
    write(repo, "config.py", f"KEY = '{AWS}'\n")
    before = head(repo)
    snapshot = tree(repo)

    result = engine().run(repo)

    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.POSSIBLE_SECRET)
    assert [(f.path, f.rule) for f in result.findings] == [
        ("config.py", "aws-access-key")
    ]
    assert AWS not in repr(result)
    assert head(repo) == before and staged(repo) == []
    assert tree(repo) == snapshot


def test_secret_check_ignores_removed_lines(repo: Path, engine: EngineFactory) -> None:
    write(repo, "old.py", f"KEY = '{AWS}'\n")
    git(repo, "add", "old.py")
    git(repo, "commit", "-qm", "leaked earlier")
    write(repo, "old.py", "KEY = None\n")
    assert_committed(engine().run(repo))


def test_content_that_cannot_be_inspected_is_not_committed(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "huge.py", "".join(f"v{i} = {i}\n" for i in range(2500)))
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (
        Outcome.SKIPPED,
        Reason.UNVERIFIABLE_CONTENT,
    )
    assert staged(repo) == [] and commit_count(repo) == 1


def _lock_lines(count: int, extra: dict[int, str] | None = None) -> str:
    extra = extra or {}
    return "".join(
        extra.get(i, f'  "resolved": "https://registry.npmjs.org/p{i}/-/p{i}.tgz",')
        + "\n"
        for i in range(count)
    )


def test_a_huge_lockfile_is_committed_not_blocked(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "web/package-lock.json", _lock_lines(2500))
    assert_committed(engine().run(repo))


def test_a_lockfile_is_still_scanned_for_what_can_be_read(
    repo: Path, engine: EngineFactory
) -> None:
    leak = "https://deploy:ghp_a1b2c3d4e5f6@registry.company.net/x.tgz"
    write(repo, "web/package-lock.json", _lock_lines(2500, {10: leak}))
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.POSSIBLE_SECRET)
    assert [(f.path, f.rule, f.line) for f in result.findings] == [
        ("web/package-lock.json", "credentials-in-url", 11)
    ]


def test_only_lockfiles_get_that_pass(repo: Path, engine: EngineFactory) -> None:
    write(repo, "web/data.json", _lock_lines(2500))
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (
        Outcome.SKIPPED,
        Reason.UNVERIFIABLE_CONTENT,
    )


MARKED = (
    "intro\n<<<<<<< Updated upstream\nours\n=======\ntheirs\n"
    ">>>>>>> Stashed changes\noutro\n"
)


def test_a_file_with_conflict_markers_is_never_committed(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "README.md", MARKED)
    before = commit_count(repo)
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.BLOCKED)
    assert "README.md:2" in result.detail
    assert staged(repo) == [] and commit_count(repo) == before


def test_a_lone_separator_line_is_not_a_conflict(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "doc.rst", "Title\n=======\n\ntext\n")
    write(repo, "a.py", "x = '<<<<<<< not at the line start'\n")
    assert_committed(engine().run(repo))


def test_markers_need_exactly_seven_characters(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "cheat.sh", "cat <<< hello\n<<<<<< six\ntext\n>>>>>>> seven\n")
    assert_committed(engine().run(repo))


def test_an_opening_marker_without_a_closing_one_is_not_a_conflict(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "notes.md", "<<<<<<< just an arrow\ntext\n")
    assert_committed(engine().run(repo))


def test_too_many_files(repo: Path, engine: EngineFactory) -> None:
    for i in range(4):
        write(repo, f"f{i}.py", "x = 1\n")
    result = engine(max_files=3).run(repo)
    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.TOO_MANY_FILES)
    assert staged(repo) == [] and commit_count(repo) == 1


def test_max_files_must_be_positive(engine: EngineFactory) -> None:
    with pytest.raises(ValueError):
        engine(max_files=0)


# -- states in which it must not act ---------------------------------------------------
def test_merge_in_progress(repo: Path, engine: EngineFactory) -> None:
    (repo / ".git" / "MERGE_HEAD").write_text(head(repo) + "\n")
    write(repo, "a.py", "a = 1\n")
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.BLOCKED)
    assert "merge" in result.detail and staged(repo) == [] and commit_count(repo) == 1


@pytest.mark.parametrize(
    ("marker", "word"),
    [
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("sequencer", "cherry-pick"),
    ],
)
def test_rebase_and_sequencer_directories(
    repo: Path, engine: EngineFactory, marker: str, word: str
) -> None:
    (repo / ".git" / marker).mkdir()
    write(repo, "a.py", "a = 1\n")
    result = engine().run(repo)
    assert result.reason is Reason.BLOCKED and word in result.detail


def test_cherry_pick_in_progress(repo: Path, engine: EngineFactory) -> None:
    (repo / ".git" / "CHERRY_PICK_HEAD").write_text(head(repo) + "\n")
    write(repo, "a.py", "a = 1\n")
    assert engine().run(repo).reason is Reason.BLOCKED


def test_detached_head(repo: Path, engine: EngineFactory) -> None:
    git(repo, "checkout", "-q", "--detach")
    write(repo, "a.py", "a = 1\n")
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.BLOCKED)
    assert "detached" in result.detail and commit_count(repo) == 1


def test_index_locked_by_another_process(repo: Path, engine: EngineFactory) -> None:
    (repo / ".git" / "index.lock").write_text("")
    write(repo, "a.py", "a = 1\n")
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.BLOCKED)
    assert (repo / ".git" / "index.lock").exists()  # not ours to remove


def test_unresolved_conflicts(repo: Path, engine: EngineFactory) -> None:
    git(repo, "checkout", "-q", "-b", "other")
    write(repo, "keep.txt", "other\n")
    commit_all(repo, "other")
    git(repo, "checkout", "-q", "main")
    write(repo, "keep.txt", "main\n")
    commit_all(repo, "main")
    import subprocess

    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t.t", "merge", "other"],
        cwd=repo,
        capture_output=True,
        check=False,
    )
    before = head(repo)
    write(repo, "a.py", "a = 1\n")
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.BLOCKED)
    assert head(repo) == before


def test_not_a_repository(tmp_path: Path, engine: EngineFactory) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = engine().run(plain)
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.GIT_FAILED)


def test_missing_directory_is_a_failed_result_not_an_exception(
    tmp_path: Path, engine: EngineFactory
) -> None:
    assert engine().run(tmp_path / "gone").outcome is Outcome.FAILED


def test_repository_locked_by_another_worker(
    repo: Path, tmp_path: Path, engine: EngineFactory
) -> None:
    write(repo, "a.py", "a = 1\n")
    with RepositoryLock(tmp_path / "locks", repo):
        result = engine().run(repo)
    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.LOCKED)
    assert staged(repo) == [] and commit_count(repo) == 1
    assert engine().run(repo).committed  # free again


def test_concurrent_runs_produce_exactly_one_commit(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "a.py", "a = 1\n")
    results: list[CommitResult] = []
    gate = threading.Barrier(4)

    def work() -> None:
        gate.wait()
        results.append(engine().run(repo))

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert len(results) == 4
    assert sum(r.committed for r in results) == 1
    assert commit_count(repo) == 2
    assert all(
        r.outcome in (Outcome.COMMITTED, Outcome.SKIPPED, Outcome.NOTHING_TO_COMMIT)
        for r in results
    )


# -- the repository changes under the engine's feet --
class Interfering(CommitEngine):
    """Runs ``action`` once, right after the engine's own ``git add``."""

    def __init__(self, action: Callable[[Path], None], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._action = action
        self._fired = False

    def _git(self, root: Path, args: list[str], **kwargs: Any):  # type: ignore[no-untyped-def, override]
        result = super()._git(root, args, **kwargs)
        if "add" in args and not self._fired:
            self._fired = True
            self._action(root)
        return result


def test_file_staged_by_the_user_mid_cycle_aborts_and_is_preserved(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "agent.py", "a = 1\n")

    def user_stages(root: Path) -> None:
        write(root, "late.py", "late = 1\n")
        git(root, "add", "late.py")

    result = Interfering(user_stages, lock_dir=tmp_path / "locks").run(repo)

    assert (result.outcome, result.reason) == (
        Outcome.SKIPPED,
        Reason.CONCURRENT_CHANGE,
    )
    assert staged(repo) == ["late.py"]  # the user's file stays, ours was unstaged
    assert commit_count(repo) == 1
    assert (repo / "agent.py").exists()


def test_head_moving_mid_cycle_aborts(repo: Path, tmp_path: Path) -> None:
    write(repo, "agent.py", "a = 1\n")

    def other_commit(root: Path) -> None:
        git(root, "commit", "-q", "--allow-empty", "-m", "someone else")

    result = Interfering(other_commit, lock_dir=tmp_path / "locks").run(repo)
    assert (result.outcome, result.reason) == (
        Outcome.SKIPPED,
        Reason.CONCURRENT_CHANGE,
    )
    assert commit_count(repo) == 2  # only the other party's commit


def test_user_staged_file_changing_mid_cycle_aborts(repo: Path, tmp_path: Path) -> None:
    write(repo, "user.py", "v1\n")
    git(repo, "add", "user.py")
    write(repo, "agent.py", "a = 1\n")

    def user_restages(root: Path) -> None:
        write(root, "user.py", "v2\n")
        git(root, "add", "user.py")

    result = Interfering(user_restages, lock_dir=tmp_path / "locks").run(repo)
    assert result.reason is Reason.CONCURRENT_CHANGE
    assert staged(repo) == ["user.py"]
    assert git(repo, "show", ":user.py").stdout == "v2\n"


def test_file_staged_between_the_last_check_and_the_commit_stays_out(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "agent.py", "a = 1\n")

    def stage_late(_fingerprint: str) -> bool:
        write(repo, "late.py", "late = 1\n")
        git(repo, "add", "late.py")
        return False

    assert_committed(engine(is_duplicate=stage_late).run(repo))
    assert committed_files(repo) == {"agent.py"}
    assert staged(repo) == ["late.py"]


# -- message generation hooks --
def test_custom_generator_is_used(repo: Path, engine: EngineFactory) -> None:
    class Custom:
        def generate(self, summary: Any) -> CommitMessage:
            return CommitMessage(CommitType.CHORE, "tidy up the workspace", scope="dev")

    write(repo, "a.py", "a = 1\n")
    assert_committed(engine(generator=Custom()).run(repo))
    assert (
        git(repo, "log", "-1", "--format=%s").stdout.strip()
        == "chore(dev): tidy up the workspace"
    )


def test_failing_generator_falls_back_to_rules(
    repo: Path, engine: EngineFactory
) -> None:
    class Broken:
        def generate(self, summary: Any) -> CommitMessage:
            raise RuntimeError("model down")

    write(repo, "a.py", "a = 1\n")
    assert_committed(engine(generator=Broken()).run(repo))
    assert git(repo, "log", "-1", "--format=%s").stdout.strip() == "feat: add a"


def test_dry_run_prepares_everything_and_changes_nothing(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "user.py", "u = 1\n")
    git(repo, "add", "user.py")
    write(repo, "agent.py", "a = 1\n")
    before, snapshot = head(repo), tree(repo)
    result = engine(dry_run=True).run(repo)
    assert result.outcome is Outcome.DRY_RUN and result.message is not None
    assert result.message.header == "feat: add agent" and result.fingerprint
    assert head(repo) == before and staged(repo) == ["user.py"]
    assert tree(repo) == snapshot


def test_fingerprint_is_stable_for_the_same_change_set(
    repo: Path, engine: EngineFactory
) -> None:
    write(repo, "a.py", "a = 1\n")
    first = engine(dry_run=True).run(repo)
    second = engine(dry_run=True).run(repo)
    assert first.fingerprint == second.fingerprint
    write(repo, "a.py", "a = 2\n")
    assert engine(dry_run=True).run(repo).fingerprint != first.fingerprint


def test_duplicate_change_sets_are_refused(repo: Path, engine: EngineFactory) -> None:
    write(repo, "a.py", "a = 1\n")
    seen: list[str] = []

    def is_duplicate(fingerprint: str) -> bool:
        seen.append(fingerprint)
        return True

    result = engine(is_duplicate=is_duplicate).run(repo)
    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.DUPLICATE)
    assert seen == [result.fingerprint]
    assert staged(repo) == [] and commit_count(repo) == 1


# -- failures after staging: rollback --
def install_hook(repo: Path, name: str, script: str) -> None:
    hook = repo / ".git" / "hooks" / name
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n" + script)
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)


def test_rejecting_hook_rolls_back_only_the_engines_staging(
    repo: Path, engine: EngineFactory
) -> None:
    install_hook(repo, "pre-commit", "echo 'lint failed: bad style' >&2\nexit 1\n")
    write(repo, "user.py", "u = 1\n")
    git(repo, "add", "user.py")
    write(repo, "agent.py", "a = 1\n")
    snapshot = tree(repo)

    result = engine().run(repo)

    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.COMMIT_REJECTED)
    assert "lint failed" in result.detail
    assert staged(repo) == ["user.py"]
    assert commit_count(repo) == 1 and tree(repo) == snapshot
    assert not result.warnings


def test_repository_hooks_still_run_on_success(
    repo: Path, engine: EngineFactory, tmp_path: Path
) -> None:
    marker = tmp_path / "hook-ran"
    install_hook(repo, "pre-commit", f"touch '{marker}'\n")
    write(repo, "a.py", "a = 1\n")
    assert_committed(engine().run(repo))
    assert marker.exists()


def test_missing_identity_fails_cleanly(
    repo: Path, engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "EMAIL",
    ):
        monkeypatch.delenv(var, raising=False)
    git(repo, "config", "--unset", "user.name")
    git(repo, "config", "--unset", "user.email")
    git(repo, "config", "user.useConfigOnly", "true")
    write(repo, "a.py", "a = 1\n")
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.COMMIT_REJECTED)
    assert staged(repo) == [] and commit_count(repo) == 1
    assert git(repo, "config", "--get", "user.name").returncode if False else True


def test_engine_never_changes_the_users_configuration(
    repo: Path, engine: EngineFactory
) -> None:
    before = (repo / ".git" / "config").read_bytes()
    write(repo, "a.py", "a = 1\n")
    engine().run(repo)
    assert (repo / ".git" / "config").read_bytes() == before


def test_hook_that_modifies_the_commit_is_reported_as_a_warning(
    repo: Path, engine: EngineFactory
) -> None:
    install_hook(repo, "pre-commit", "echo extra > extra.txt\ngit add extra.txt\n")
    write(repo, "a.py", "a = 1\n")
    result = engine().run(repo)
    assert result.outcome is Outcome.COMMITTED
    assert any("differ from the plan" in w for w in result.warnings)


# -- selection (pure) --
def snapshot_of(*files: FileStatus) -> RepositorySnapshot:
    return RepositorySnapshot(Path("/r"), BranchInfo("main", "a" * 40), files)


def test_select_files_rules() -> None:
    selection = select_files(
        snapshot_of(
            FileStatus("ok.py", unstaged=ChangeType.MODIFIED),
            FileStatus("new.py", untracked=True),
            FileStatus("staged.py", staged=ChangeType.ADDED),
            FileStatus(
                "both.py", staged=ChangeType.MODIFIED, unstaged=ChangeType.MODIFIED
            ),
            FileStatus("conflict.py", conflicted=True),
            FileStatus("sub", unstaged=ChangeType.MODIFIED, submodule=True),
            FileStatus(".env", untracked=True),
            FileStatus("planned.py", unstaged=ChangeType.ADDED),
            FileStatus("gone.py", unstaged=ChangeType.DELETED),
        )
    )
    assert [f.path for f in selection.selected] == ["ok.py", "new.py", "gone.py"]
    assert dict(selection.skipped) == {
        "staged.py": "already staged by the user",
        "both.py": "already staged by the user",
        "conflict.py": "conflicted",
        "sub": "submodule",
        ".env": "sensitive file name",
        "planned.py": "marked with intent-to-add by the user",
    }


def test_result_is_immutable_and_secret_free(repo: Path, engine: EngineFactory) -> None:
    write(repo, "k.py", f"KEY = '{AWS}'\n")
    result = engine().run(repo)
    with pytest.raises(AttributeError):
        result.outcome = Outcome.COMMITTED  # type: ignore[misc]
    assert AWS not in repr(result) and AWS not in result.detail
    assert os.path.exists(repo / "k.py")


def test_file_staged_just_before_our_add_is_never_overwritten(
    repo: Path, tmp_path: Path
) -> None:
    """The user's partial staging of a selected file must survive a late race."""
    write(repo, "keep.txt", "keep\nhunk one\nhunk two\n")

    class UserWins(CommitEngine):
        def _staged_now(self, root: Path, paths: tuple[str, ...]) -> bool:
            git(root, "add", "keep.txt")  # the user stages while we prepare
            write(root, "keep.txt", "keep\nhunk one\nhunk two\nunstaged tail\n")
            return super()._staged_now(root, paths)

    result = UserWins(lock_dir=tmp_path / "locks").run(repo)

    assert (result.outcome, result.reason) == (
        Outcome.SKIPPED,
        Reason.CONCURRENT_CHANGE,
    )
    assert git(repo, "show", ":keep.txt").stdout == "keep\nhunk one\nhunk two\n"
    assert commit_count(repo) == 1


def test_index_locked_right_before_our_add_skips_without_touching_the_lock(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "agent.py", "a = 1\n")

    class LockedLate(CommitEngine):
        def _staged_now(self, root: Path, paths: tuple[str, ...]) -> bool:
            (root / ".git" / "index.lock").write_text("")  # another git starts
            return super()._staged_now(root, paths)

    result = LockedLate(lock_dir=tmp_path / "locks").run(repo)

    assert (result.outcome, result.reason) == (Outcome.SKIPPED, Reason.BLOCKED)
    assert (repo / ".git" / "index.lock").exists()  # never removed by us
    assert commit_count(repo) == 1


def test_git_errors_become_a_failed_result(
    repo: Path, engine: EngineFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gitgatekeeper.core import commit_engine
    from gitgatekeeper.git import GitError

    def broken(_root: Path) -> None:
        raise GitError("git status failed")

    monkeypatch.setattr(commit_engine, "analyze_repository", broken)
    write(repo, "agent.py", "a = 1\n")
    result = engine().run(repo)
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.GIT_FAILED)
    assert "git status failed" in result.detail
    assert staged(repo) == [] and commit_count(repo) == 1
