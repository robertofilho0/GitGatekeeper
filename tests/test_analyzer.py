"""Analyzer tests against real repositories in awkward states."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from gitgatekeeper.git import (
    BranchInfo,
    ChangeType,
    FileStatus,
    GitError,
    Operation,
    RepositorySnapshot,
    analyze_repository,
    detect_operations,
)
from gitgatekeeper.git.repository import _git_env, run_git

from .conftest import RepoFactory


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true"}
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
        env=env,
    )


def write(repo: Path, name: str, text: str) -> Path:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def commit_all(repo: Path, message: str = "c") -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    """A repository on branch ``main`` with one commit (``base.txt``)."""
    path = make_repo("work")
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    write(path, "base.txt", "base\n")
    commit_all(path, "base")
    return path


def by_path(snapshot: RepositorySnapshot) -> dict[str, FileStatus]:
    return {f.path: f for f in snapshot.files}


# -- basic states ---------------------------------------------------------
def test_clean_repository(repo: Path) -> None:
    snap = analyze_repository(repo)
    assert snap.is_clean and snap.files == ()
    assert snap.root == repo
    assert snap.branch.name == "main" and snap.branch.oid is not None
    assert snap.operations == () and not snap.index_locked
    assert snap.blockers == ()


def test_empty_repository_has_unborn_branch(make_repo: RepoFactory) -> None:
    path = make_repo("fresh")
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    write(path, "first.txt", "x")
    snap = analyze_repository(path)
    assert snap.branch.unborn and snap.branch.oid is None
    assert [f.path for f in snap.untracked] == ["first.txt"]
    assert snap.blockers == ()  # an initial commit is perfectly possible


def test_analyzing_a_subdirectory_reports_the_root(repo: Path) -> None:
    sub = repo / "deep" / "dir"
    sub.mkdir(parents=True)
    assert analyze_repository(sub).root == repo


def test_untracked_files_are_listed_individually(repo: Path) -> None:
    write(repo, "newdir/a.py", "1")
    write(repo, "newdir/b.py", "2")
    snap = analyze_repository(repo)
    assert {f.path for f in snap.untracked} == {"newdir/a.py", "newdir/b.py"}
    assert snap.staged == () and snap.unstaged == ()


def test_unstaged_modification_and_deletion(repo: Path) -> None:
    write(repo, "keep.txt", "k")
    write(repo, "gone.txt", "g")
    commit_all(repo)
    write(repo, "keep.txt", "changed")
    (repo / "gone.txt").unlink()
    snap = analyze_repository(repo)
    files = by_path(snap)
    assert files["keep.txt"].unstaged is ChangeType.MODIFIED
    assert files["gone.txt"].unstaged is ChangeType.DELETED
    assert snap.staged == ()
    assert [f.path for f in snap.files_with(ChangeType.DELETED)] == ["gone.txt"]


def test_staged_only(repo: Path) -> None:
    write(repo, "added.txt", "a")
    write(repo, "base.txt", "edited\n")
    git(repo, "add", "added.txt", "base.txt")
    snap = analyze_repository(repo)
    files = by_path(snap)
    assert files["added.txt"].staged is ChangeType.ADDED
    assert files["base.txt"].staged is ChangeType.MODIFIED
    assert snap.unstaged == () and snap.untracked == ()


def test_same_file_staged_and_unstaged(repo: Path) -> None:
    write(repo, "base.txt", "staged version\n")
    git(repo, "add", "base.txt")
    write(repo, "base.txt", "staged version\nplus more\n")
    entry = by_path(analyze_repository(repo))["base.txt"]
    assert entry.staged is ChangeType.MODIFIED
    assert entry.unstaged is ChangeType.MODIFIED
    assert entry.changes == {ChangeType.MODIFIED}


def test_staged_rename_keeps_original_path(repo: Path) -> None:
    git(repo, "mv", "base.txt", "renamed.txt")
    snap = analyze_repository(repo)
    (entry,) = snap.files_with(ChangeType.RENAMED)
    assert entry.path == "renamed.txt" and entry.orig_path == "base.txt"
    assert entry.staged is ChangeType.RENAMED


def test_staged_deletion(repo: Path) -> None:
    git(repo, "rm", "-q", "base.txt")
    assert by_path(analyze_repository(repo))["base.txt"].staged is ChangeType.DELETED


def test_gitignored_files_are_not_reported(repo: Path) -> None:
    write(repo, ".gitignore", "*.log\n")
    commit_all(repo)
    write(repo, "debug.log", "noise")
    assert analyze_repository(repo).is_clean


# -- awkward file names ---------------------------------------------------
def test_unusual_file_names(repo: Path) -> None:
    names = [
        "with space.txt",
        "new\nline.txt",
        "açaí ✓.txt",
        "-dash.txt",
        "quo\"te'.txt",
    ]
    for name in names:
        write(repo, name, "x")
    assert {f.path for f in analyze_repository(repo).untracked} == set(names)


def test_non_utf8_file_name_round_trips(repo: Path) -> None:
    raw = os.fsencode(repo) + b"/bad\xff\xfename.txt"
    with open(raw, "w", encoding="utf-8") as handle:
        handle.write("x")
    (entry,) = analyze_repository(repo).untracked
    assert os.fsencode(entry.path) == b"bad\xff\xfename.txt"


# -- branch / upstream ----------------------------------------------------
def test_detached_head_is_reported_and_blocks(repo: Path) -> None:
    git(repo, "checkout", "-q", "--detach")
    snap = analyze_repository(repo)
    assert snap.branch.detached and snap.branch.name is None
    assert "HEAD is detached" in snap.blockers


def test_ahead_and_behind_counts(repo: Path, tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "-u", "origin", "main")
    snap = analyze_repository(repo)
    assert snap.branch.upstream == "origin/main"
    assert (snap.branch.ahead, snap.branch.behind) == (0, 0)

    write(repo, "local.txt", "l")
    commit_all(repo, "local")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", "-b", "main", str(remote), str(other))
    write(other, "remote.txt", "r")
    commit_all(other, "remote")
    git(other, "push", "-q", "origin", "HEAD:main")
    git(repo, "fetch", "-q")

    branch = analyze_repository(repo).branch
    assert (branch.ahead, branch.behind) == (1, 1)


def test_branch_without_upstream(repo: Path) -> None:
    branch = analyze_repository(repo).branch
    assert branch.upstream is None and branch.ahead is None


# -- operations in progress -----------------------------------------------
def diverge(repo: Path) -> None:
    """Leave ``main`` and ``other`` with conflicting edits of base.txt."""
    git(repo, "checkout", "-q", "-b", "other")
    write(repo, "base.txt", "other\n")
    commit_all(repo, "other change")
    git(repo, "checkout", "-q", "main")
    write(repo, "base.txt", "main\n")
    commit_all(repo, "main change")


def test_merge_in_progress(repo: Path) -> None:
    diverge(repo)
    assert git(repo, "merge", "other", check=False).returncode != 0
    snap = analyze_repository(repo)
    assert Operation.MERGE in snap.operations
    assert [f.path for f in snap.conflicted] == ["base.txt"]
    assert "merge in progress" in snap.blockers
    assert "unresolved merge conflicts" in snap.blockers


def test_rebase_in_progress(repo: Path) -> None:
    diverge(repo)
    git(repo, "checkout", "-q", "other")
    assert git(repo, "rebase", "main", check=False).returncode != 0
    snap = analyze_repository(repo)
    assert Operation.REBASE in snap.operations
    assert snap.conflicted
    assert "rebase in progress" in snap.blockers


def test_cherry_pick_in_progress(repo: Path) -> None:
    diverge(repo)
    assert git(repo, "cherry-pick", "other", check=False).returncode != 0
    snap = analyze_repository(repo)
    assert Operation.CHERRY_PICK in snap.operations
    assert "cherry-pick in progress" in snap.blockers


def test_revert_in_progress(repo: Path) -> None:
    write(repo, "base.txt", "v1\n")
    commit_all(repo, "v1")
    first = git(repo, "rev-parse", "HEAD").stdout.strip()
    write(repo, "base.txt", "v2\n")
    commit_all(repo, "v2")
    assert git(repo, "revert", "--no-edit", first, check=False).returncode != 0
    snap = analyze_repository(repo)
    assert Operation.REVERT in snap.operations


def test_finished_operation_leaves_no_blockers(repo: Path) -> None:
    diverge(repo)
    git(repo, "merge", "other", check=False)
    write(repo, "base.txt", "resolved\n")
    git(repo, "add", "base.txt")
    git(repo, "commit", "-qm", "merge")
    snap = analyze_repository(repo)
    assert snap.operations == () and snap.blockers == ()


def test_operations_marker_files(tmp_path: Path) -> None:
    assert detect_operations(tmp_path) == ()

    (tmp_path / "BISECT_LOG").write_text("")
    (tmp_path / "rebase-apply").mkdir()
    assert detect_operations(tmp_path) == (Operation.REBASE, Operation.BISECT)

    (tmp_path / "rebase-apply" / "applying").write_text("")
    assert detect_operations(tmp_path) == (Operation.BISECT, Operation.APPLY_MAILBOX)

    (tmp_path / "rebase-merge").mkdir()
    assert Operation.REBASE in detect_operations(tmp_path)


@pytest.mark.parametrize(
    ("todo", "expected"),
    [
        ("pick abc123 subject\n", Operation.CHERRY_PICK),
        ("# comment\n\nrevert abc123 subject\n", Operation.REVERT),
        ("", Operation.CHERRY_PICK),
    ],
)
def test_sequencer_between_steps(
    tmp_path: Path, todo: str, expected: Operation
) -> None:
    (tmp_path / "sequencer").mkdir()
    (tmp_path / "sequencer" / "todo").write_text(todo)
    assert detect_operations(tmp_path) == (expected,)


def test_sequencer_with_unreadable_todo_is_still_flagged(tmp_path: Path) -> None:
    (tmp_path / "sequencer").mkdir()  # no todo file at all
    assert detect_operations(tmp_path) == (Operation.CHERRY_PICK,)


# -- locks, worktrees, isolation -------------------------------------------
def test_index_lock_is_reported(repo: Path) -> None:
    (repo / ".git" / "index.lock").write_text("")
    snap = analyze_repository(repo)
    assert snap.index_locked
    assert "index is locked by another Git process" in snap.blockers


def test_linked_worktree_uses_its_own_git_dir(repo: Path, tmp_path: Path) -> None:
    diverge(repo)
    worktree = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(worktree), "other")
    assert git(worktree, "merge", "main", check=False).returncode != 0

    wt_snap = analyze_repository(worktree)
    assert wt_snap.root == worktree.resolve()
    assert wt_snap.branch.name == "other"
    assert Operation.MERGE in wt_snap.operations

    main_snap = analyze_repository(repo)  # the main work tree is unaffected
    assert main_snap.operations == () and main_snap.is_clean


def test_analysis_does_not_touch_the_index(repo: Path) -> None:
    # Bump the mtime so the index entry is stale: a plain `git status` would
    # refresh and rewrite the index; the analyzer must not.
    target = repo / "base.txt"
    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    index = repo / ".git" / "index"
    before = (index.stat().st_mtime_ns, index.read_bytes())

    analyze_repository(repo)

    assert (index.stat().st_mtime_ns, index.read_bytes()) == before
    assert not (repo / ".git" / "index.lock").exists()


def test_analysis_does_not_change_repository_state(repo: Path) -> None:
    write(repo, "staged.txt", "s")
    git(repo, "add", "staged.txt")
    write(repo, "loose.txt", "l")
    before = git(repo, "status", "--porcelain").stdout
    analyze_repository(repo)
    assert git(repo, "status", "--porcelain").stdout == before


def test_git_environment_forbids_optional_locks_and_prompts() -> None:
    env = _git_env()
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_run_git_accepts_custom_timeout(repo: Path) -> None:
    assert run_git(["rev-parse", "HEAD"], cwd=repo, timeout=5).returncode == 0


# -- failures -------------------------------------------------------------
def test_not_a_repository(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitError, match="not a Git repository"):
        analyze_repository(plain)


def test_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(GitError):
        analyze_repository(tmp_path / "ghost")


def test_status_failure_is_reported(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gitgatekeeper.git import analyzer

    real = analyzer.run_git

    def failing(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[0] == "status":
            return subprocess.CompletedProcess(args, 128, "", "fatal: broken index")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(analyzer, "run_git", failing)
    with pytest.raises(GitError, match="broken index"):
        analyze_repository(repo)


def test_git_dir_failure_is_reported(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gitgatekeeper.git import analyzer

    real = analyzer.run_git

    def failing(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[0] == "rev-parse" and "--absolute-git-dir" in args:
            return subprocess.CompletedProcess(args, 128, "", "fatal: nope")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(analyzer, "run_git", failing)
    with pytest.raises(GitError, match="Git directory"):
        analyze_repository(repo)


# -- model helpers --------------------------------------------------------
def test_snapshot_helpers() -> None:
    snap = RepositorySnapshot(
        root=Path("/r"),
        branch=BranchInfo(name="main", oid="x"),
        files=(
            FileStatus("a", staged=ChangeType.ADDED),
            FileStatus("b", staged=ChangeType.MODIFIED, unstaged=ChangeType.DELETED),
            FileStatus("c", untracked=True),
            FileStatus("d", conflicted=True),
        ),
    )
    assert [f.path for f in snap.staged] == ["a", "b"]
    assert [f.path for f in snap.unstaged] == ["b"]
    assert [f.path for f in snap.untracked] == ["c"]
    assert [f.path for f in snap.conflicted] == ["d"]
    assert [f.path for f in snap.files_with(ChangeType.DELETED)] == ["b"]
    assert not snap.is_clean
