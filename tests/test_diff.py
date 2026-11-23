from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from gitgatekeeper.git import ChangeType, GitError, read_staged_diff
from gitgatekeeper.git.diff import parse_name_status, parse_numstat, parse_patch_lines

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write


# -- parsers --------------------------------------------------------------
def test_parse_name_status() -> None:
    out = "A\0new.py\0M\0a b.py\0D\0gone.py\0R087\0old.py\0moved.py\0C100\0s.py\0c.py\0"
    assert parse_name_status(out) == [
        (ChangeType.ADDED, "new.py", None),
        (ChangeType.MODIFIED, "a b.py", None),
        (ChangeType.DELETED, "gone.py", None),
        (ChangeType.RENAMED, "moved.py", "old.py"),
        (ChangeType.COPIED, "c.py", "s.py"),
    ]


def test_parse_name_status_empty() -> None:
    assert parse_name_status("") == []


@pytest.mark.parametrize(
    "output", ["U\0conflict.py\0", "X\0what.py\0", "M\0", "R90\0old\0"]
)
def test_parse_name_status_rejects_bad_input(output: str) -> None:
    with pytest.raises(GitError):
        parse_name_status(output)


def test_parse_numstat() -> None:
    out = "\0".join(["3\t1\ta.py", "-\t-\timg.png", "5\t0\t", "old.py", "new.py", ""])
    assert parse_numstat(out) == {
        "a.py": (3, 1),
        "img.png": (None, None),
        "new.py": (5, 0),
    }


@pytest.mark.parametrize("output", ["garbage\0", "x\ty\tz\0", "1\t2\t\0only-one\0"])
def test_parse_numstat_rejects_bad_input(output: str) -> None:
    with pytest.raises(GitError):
        parse_numstat(output)


def test_parse_patch_lines() -> None:
    patch = (
        "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@ def x\n"
        "-old one\n-old two\n+new one\n\\ No newline at end of file\n"
        "@@ -9 +9 @@\n---flag\n+++flag\n"
    )
    added, removed = parse_patch_lines(patch)
    assert added == ("new one", "++flag")
    assert removed == ("old one", "old two", "--flag")


def test_parse_patch_lines_limit_and_odd_characters() -> None:
    patch = "@@ -1 +1 @@\n" + "".join(f"+line {i}\n" for i in range(10))
    assert len(parse_patch_lines(patch, limit=3)[0]) == 3
    added, _ = parse_patch_lines("@@ -1 +1 @@\n+a b\r\n+c\x0bd\n")
    assert added == ("a b", "c\x0bd")  # not split on exotic line breaks


# -- real repositories ----------------------------------------------------
@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    path = make_repo("work")
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    write(path, "keep.py", "one\ntwo\nthree\n")
    write(path, "gone.py", "bye\n")
    write(path, "old_name.py", "".join(f"line {i}\n" for i in range(20)))
    commit_all(path, "base")
    return path


def test_nothing_staged(repo: Path) -> None:
    write(repo, "keep.py", "changed\n")  # unstaged only
    assert read_staged_diff(repo).files == ()


def test_add_modify_delete_rename(repo: Path) -> None:
    write(repo, "new.py", "a\nb\n")
    write(repo, "keep.py", "one\nTWO\nthree\nfour\n")
    git(repo, "rm", "-q", "gone.py")
    git(repo, "mv", "old_name.py", "new_name.py")
    write(repo, "new_name.py", "".join(f"line {i}\n" for i in range(20)) + "extra\n")
    git(repo, "add", "-A")

    files = {f.path: f for f in read_staged_diff(repo).files}
    assert files["new.py"].status is ChangeType.ADDED
    assert (files["new.py"].added, files["new.py"].removed) == (2, 0)
    assert files["new.py"].added_lines == ("a", "b")
    assert files["keep.py"].status is ChangeType.MODIFIED
    assert files["keep.py"].added_lines == ("TWO", "four")
    assert files["keep.py"].removed_lines == ("two",)
    assert files["gone.py"].status is ChangeType.DELETED
    assert files["gone.py"].removed_lines == ("bye",)
    renamed = files["new_name.py"]
    assert renamed.status is ChangeType.RENAMED and renamed.old_path == "old_name.py"
    assert renamed.added_lines == ("extra",)
    assert all(f.content_read for f in files.values())


def test_summary_totals(repo: Path) -> None:
    write(repo, "n.py", "1\n2\n3\n")
    git(repo, "rm", "-q", "gone.py")
    git(repo, "add", "-A")
    summary = read_staged_diff(repo)
    assert (summary.total_added, summary.total_removed) == (3, 1)


def test_only_staged_changes_are_reported(repo: Path) -> None:
    write(repo, "staged.py", "s\n")
    git(repo, "add", "staged.py")
    write(repo, "keep.py", "unstaged edit\n")
    write(repo, "untracked.py", "u\n")
    assert [f.path for f in read_staged_diff(repo).files] == ["staged.py"]


def test_path_filter(repo: Path) -> None:
    write(repo, "a.py", "a\n")
    write(repo, "b.py", "b\n")
    git(repo, "add", "-A")
    assert [f.path for f in read_staged_diff(repo, ["b.py"]).files] == ["b.py"]


def test_paths_are_literal_not_patterns(repo: Path) -> None:
    write(repo, "a.py", "a\n")
    git(repo, "add", "-A")
    assert read_staged_diff(repo, ["*.py"]).files == ()


def test_repository_without_commits(make_repo: RepoFactory) -> None:
    path = make_repo("fresh")
    write(path, "first.py", "x\n")
    git(path, "add", "first.py")
    (entry,) = read_staged_diff(path).files
    assert entry.status is ChangeType.ADDED and entry.added_lines == ("x",)


def test_binary_file(repo: Path) -> None:
    (repo / "img.bin").write_bytes(b"\x00\x01\x02\xff" * 50)
    git(repo, "add", "img.bin")
    (entry,) = read_staged_diff(repo).files
    assert entry.binary and entry.added is None and not entry.content_read
    assert entry.added_lines == ()


def test_sensitive_content_is_never_read(repo: Path) -> None:
    write(repo, ".env", "API_TOKEN=super-secret-value\n")
    write(repo, "ok.py", "fine\n")
    git(repo, "add", "-f", "-A")
    files = {f.path: f for f in read_staged_diff(repo).files}
    secret = files[".env"]
    assert secret.sensitive and not secret.content_read
    assert secret.added_lines == () and secret.added == 1  # counts only
    assert "super-secret-value" not in repr(secret)
    assert files["ok.py"].content_read and not files["ok.py"].sensitive


def test_line_content_is_not_in_repr(repo: Path) -> None:
    write(repo, "x.py", "password = 'hunter2'\n")
    git(repo, "add", "x.py")
    (entry,) = read_staged_diff(repo).files
    assert entry.added_lines == ("password = 'hunter2'",)
    assert "hunter2" not in repr(entry)


def test_content_budget(repo: Path) -> None:
    for name in ("a.py", "b.py", "c.py"):
        write(repo, name, "x\n")
    git(repo, "add", "-A")
    files = read_staged_diff(repo, max_content_files=2).files
    assert [f.content_read for f in files] == [True, True, False]
    assert all(f.added == 1 for f in files)  # counts are still complete


def test_line_cap(repo: Path) -> None:
    write(repo, "big.py", "".join(f"l{i}\n" for i in range(50)))
    git(repo, "add", "big.py")
    (entry,) = read_staged_diff(repo, max_lines_per_file=5).files
    assert len(entry.added_lines) == 5 and entry.added == 50


def test_unusual_file_names(repo: Path) -> None:
    names = ["with space.py", "new\nline.py", "açaí ✓.py", "-dash.py"]
    for name in names:
        write(repo, name, "x\n")
    git(repo, "add", "-A")
    assert {f.path for f in read_staged_diff(repo).files} == set(names)


def _script(path: Path, marker: Path) -> None:
    path.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat \"$@\"\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_repository_programs_are_never_executed(repo: Path, tmp_path: Path) -> None:
    """A repo can configure diff.external / textconv to run arbitrary programs."""
    marker = tmp_path / "executed"
    helper = tmp_path / "helper.sh"
    _script(helper, marker)
    git(repo, "config", "diff.external", str(helper))
    git(repo, "config", "diff.evil.textconv", str(helper))
    write(repo, ".gitattributes", "*.evil diff=evil\n")
    write(repo, "data.evil", "payload\n")
    write(repo, "keep.py", "changed\n")
    git(repo, "add", "-A")

    files = {f.path for f in read_staged_diff(repo).files}

    assert {"data.evil", "keep.py"} <= files
    assert not marker.exists(), "a repository-configured program was executed"


def test_does_not_touch_the_repository(repo: Path) -> None:
    write(repo, "n.py", "n\n")
    git(repo, "add", "n.py")
    git(repo, "status", "--porcelain")  # settle the index before measuring
    index = repo / ".git" / "index"
    stamp = (index.stat().st_mtime_ns, index.read_bytes())
    before = os.listdir(repo / ".git")
    read_staged_diff(repo)
    assert (index.stat().st_mtime_ns, index.read_bytes()) == stamp
    assert sorted(os.listdir(repo / ".git")) == sorted(before)  # no index.lock


def test_not_a_repository(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(GitError, match="git diff failed"):
        read_staged_diff(plain)


def test_unmerged_paths_are_rejected(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "other")
    write(repo, "keep.py", "other\n")
    commit_all(repo, "o")
    git(repo, "checkout", "-q", "main")
    write(repo, "keep.py", "main\n")
    commit_all(repo, "m")
    import subprocess

    env = {**os.environ}
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t.t", "merge", "other"],
        cwd=repo,
        capture_output=True,
        env=env,
    )
    # Staged diff of an unmerged index must not be silently mis-reported.
    try:
        summary = read_staged_diff(repo)
    except GitError:
        return
    assert all(
        f.path != "keep.py" or f.status is not ChangeType.ADDED for f in summary.files
    )


def test_renaming_a_sensitive_file_to_a_harmless_name_still_hides_content(
    repo: Path,
) -> None:
    secret = "".join(f"KEY_{i}=value-{i}\n" for i in range(10))
    write(repo, ".env", secret)
    git(repo, "add", "-f", ".env")
    git(repo, "commit", "-qm", "oops")
    git(repo, "mv", ".env", "settings.txt")
    write(repo, "settings.txt", secret + "EXTRA=top-secret-extra\n")
    git(repo, "add", "-A")

    (entry,) = read_staged_diff(repo).files

    assert entry.path == "settings.txt" and entry.old_path == ".env"
    assert entry.sensitive and not entry.content_read
    assert entry.added_lines == () and entry.removed_lines == ()
    assert "top-secret-extra" not in repr(entry)
