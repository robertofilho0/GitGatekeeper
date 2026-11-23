from __future__ import annotations

import pytest

from gitgatekeeper.git import ChangeType, FileStatus, GitError, parse_status

OID = "a" * 40
SUB = "N..."
HASHES = f"100644 100644 100644 {OID} {OID}"


def out(*records: str) -> str:
    return "\0".join(records) + "\0"


def head(name: str = "main", oid: str = OID, *extra: str) -> list[str]:
    return [f"# branch.oid {oid}", f"# branch.head {name}", *extra]


def test_branch_with_upstream_and_counts() -> None:
    branch, files = parse_status(
        out(
            *head(
                "main",
                OID,
                "# branch.upstream origin/main",
                "# branch.ab +3 -1",
            )
        )
    )
    assert branch.name == "main" and branch.oid == OID
    assert branch.upstream == "origin/main"
    assert (branch.ahead, branch.behind) == (3, 1)
    assert not branch.detached and not branch.unborn
    assert files == ()


def test_branch_without_upstream() -> None:
    branch, _ = parse_status(out(*head()))
    assert branch.upstream is None
    assert branch.ahead is None and branch.behind is None


def test_unborn_branch() -> None:
    branch, _ = parse_status(out(*head("main", "(initial)")))
    assert branch.unborn and branch.oid is None and branch.name == "main"


def test_detached_head() -> None:
    branch, _ = parse_status(out(*head("(detached)")))
    assert branch.detached and branch.name is None and branch.oid == OID


def test_branch_name_with_slash_and_space_in_value() -> None:
    branch, _ = parse_status(out(*head("feature/x-1")))
    assert branch.name == "feature/x-1"


def test_unknown_headers_are_ignored() -> None:
    branch, _ = parse_status(out(*head(), "# stash 2"))
    assert branch.name == "main"


def test_missing_branch_headers_raise() -> None:
    with pytest.raises(GitError, match="no branch headers"):
        parse_status(out("? file.txt"))


def test_malformed_ab_raises() -> None:
    with pytest.raises(GitError, match="branch.ab"):
        parse_status(out(*head(), "# branch.ab nonsense"))


@pytest.mark.parametrize(
    ("xy", "staged", "unstaged"),
    [
        (".M", None, ChangeType.MODIFIED),
        ("M.", ChangeType.MODIFIED, None),
        ("MM", ChangeType.MODIFIED, ChangeType.MODIFIED),
        ("A.", ChangeType.ADDED, None),
        ("AM", ChangeType.ADDED, ChangeType.MODIFIED),
        ("D.", ChangeType.DELETED, None),
        (".D", None, ChangeType.DELETED),
        ("T.", ChangeType.TYPE_CHANGED, None),
    ],
)
def test_ordinary_records(
    xy: str, staged: ChangeType | None, unstaged: ChangeType | None
) -> None:
    _, files = parse_status(out(*head(), f"1 {xy} {SUB} {HASHES} src/a.py"))
    assert files == (FileStatus("src/a.py", staged=staged, unstaged=unstaged),)


def test_path_with_spaces_is_kept_whole() -> None:
    _, files = parse_status(out(*head(), f"1 .M {SUB} {HASHES} my dir/my file.txt"))
    assert files[0].path == "my dir/my file.txt"


def test_rename_record_has_original_path_in_next_token() -> None:
    _, files = parse_status(
        out(*head(), f"2 R. {SUB} {HASHES} R100 new name.py", "old name.py", "? x")
    )
    assert files[0] == FileStatus(
        "new name.py", staged=ChangeType.RENAMED, orig_path="old name.py"
    )
    assert files[1] == FileStatus("x", untracked=True)  # parsing resumed correctly


def test_copy_record() -> None:
    _, files = parse_status(out(*head(), f"2 C. {SUB} {HASHES} C75 b.py", "a.py"))
    assert files[0].staged is ChangeType.COPIED and files[0].orig_path == "a.py"


def test_unmerged_record() -> None:
    record = f"u UU {SUB} 100644 100644 100644 100644 {OID} {OID} {OID} conflict.txt"
    _, files = parse_status(out(*head(), record))
    assert files == (FileStatus("conflict.txt", conflicted=True),)


def test_untracked_and_ignored() -> None:
    _, files = parse_status(out(*head(), "? new.txt", "! build/out.o"))
    assert files == (FileStatus("new.txt", untracked=True),)


def test_submodule_flag() -> None:
    _, files = parse_status(out(*head(), f"1 .M SCM. {HASHES} vendor/lib"))
    assert files[0].submodule


def test_empty_output_without_headers_raises() -> None:
    with pytest.raises(GitError):
        parse_status("")


@pytest.mark.parametrize(
    "record",
    [
        "1 .M too few fields",
        f"1 XM {SUB} {HASHES} a.py",  # unknown status letter
        f"1 M {SUB} {HASHES} a.py",  # short XY
        "2 R. truncated",
        "u UU too few",
        "Z what is this",
    ],
)
def test_malformed_records_raise(record: str) -> None:
    with pytest.raises(GitError):
        parse_status(out(*head(), record))


def test_rename_without_original_path_raises() -> None:
    with pytest.raises(GitError, match="rename"):
        parse_status("\0".join([*head(), f"2 R. {SUB} {HASHES} R100 new.py"]))
