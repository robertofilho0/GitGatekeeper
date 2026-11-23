"""Parser for ``git status --porcelain=v2 --branch -z`` output.

A pure function over text, so every record shape can be tested without a
repository. The format is documented in ``git-status(1)``; in ``-z`` mode all
records are NUL-terminated and paths are never quoted.
"""

from __future__ import annotations

from gitgatekeeper.git.models import BranchInfo, ChangeType, FileStatus
from gitgatekeeper.git.repository import GitError

_CODES = {
    "M": ChangeType.MODIFIED,
    "A": ChangeType.ADDED,
    "D": ChangeType.DELETED,
    "R": ChangeType.RENAMED,
    "C": ChangeType.COPIED,
    "T": ChangeType.TYPE_CHANGED,
}


def _change(code: str, record: str) -> ChangeType | None:
    if code == ".":
        return None
    try:
        return _CODES[code]
    except KeyError:
        raise GitError(f"unexpected status code {code!r} in {record!r}") from None


def _parse_xy(xy: str, record: str) -> tuple[ChangeType | None, ChangeType | None]:
    if len(xy) != 2:
        raise GitError(f"malformed status code in {record!r}")
    return _change(xy[0], record), _change(xy[1], record)


def _parse_branch(headers: dict[str, str]) -> BranchInfo:
    try:
        head = headers["head"]
        oid = headers["oid"]
    except KeyError:
        raise GitError("git status output has no branch headers") from None

    ahead = behind = None
    if "ab" in headers:
        try:
            ahead_text, behind_text = headers["ab"].split()
            ahead, behind = int(ahead_text.lstrip("+")), int(behind_text.lstrip("-"))
        except ValueError:
            raise GitError(f"malformed branch.ab header: {headers['ab']!r}") from None

    unborn = oid == "(initial)"
    detached = head == "(detached)"
    return BranchInfo(
        name=None if detached else head,
        oid=None if unborn else oid,
        detached=detached,
        unborn=unborn,
        upstream=headers.get("upstream"),
        ahead=ahead,
        behind=behind,
    )


def parse_status(output: str) -> tuple[BranchInfo, tuple[FileStatus, ...]]:
    """Parse ``git status --porcelain=v2 --branch -z`` output.

    Ignored entries (``!``) are skipped. Raises :class:`GitError` on anything
    that does not match the documented format, rather than guessing.
    """
    tokens = output.split("\0")
    headers: dict[str, str] = {}
    files: list[FileStatus] = []

    index = 0
    while index < len(tokens):
        record = tokens[index]
        index += 1
        if not record:
            continue

        kind = record[0]
        if record.startswith("# "):
            name, _, value = record[2:].partition(" ")
            if name.startswith("branch."):
                headers[name.removeprefix("branch.")] = value
        elif kind == "1":  # ordinary change
            parts = record.split(" ", 8)
            if len(parts) != 9:
                raise GitError(f"malformed status record: {record!r}")
            staged, unstaged = _parse_xy(parts[1], record)
            files.append(
                FileStatus(
                    path=parts[8],
                    staged=staged,
                    unstaged=unstaged,
                    submodule=parts[2].startswith("S"),
                )
            )
        elif kind == "2":  # rename or copy: the original path is the next token
            parts = record.split(" ", 9)
            if len(parts) != 10 or index >= len(tokens):
                raise GitError(f"malformed rename record: {record!r}")
            staged, unstaged = _parse_xy(parts[1], record)
            files.append(
                FileStatus(
                    path=parts[9],
                    staged=staged,
                    unstaged=unstaged,
                    orig_path=tokens[index],
                    submodule=parts[2].startswith("S"),
                )
            )
            index += 1
        elif kind == "u":  # unmerged (conflict)
            parts = record.split(" ", 10)
            if len(parts) != 11:
                raise GitError(f"malformed unmerged record: {record!r}")
            files.append(
                FileStatus(
                    path=parts[10],
                    conflicted=True,
                    submodule=parts[2].startswith("S"),
                )
            )
        elif kind == "?":
            files.append(FileStatus(path=record[2:], untracked=True))
        elif kind == "!":
            continue
        else:
            raise GitError(f"unrecognised status record: {record!r}")

    return _parse_branch(headers), tuple(files)
