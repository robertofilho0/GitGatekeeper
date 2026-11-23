"""Read-only access to the staged diff.

Safety notes
------------
* ``--no-ext-diff`` and ``--no-textconv`` stop Git from running programs that a
  repository's configuration or ``.gitattributes`` may define for diffing.
* ``--literal-pathspecs`` makes every path an exact name, never a pattern.
* Files whose names look like secrets are listed but their content is never
  read, and line content is excluded from ``repr`` so it cannot leak into logs.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from gitgatekeeper.git.models import ChangeType
from gitgatekeeper.git.repository import GitError, run_git
from gitgatekeeper.git.sensitive import is_sensitive_path

MAX_CONTENT_FILES = 40
MAX_LINES_PER_FILE = 2000
MAX_BLOB_BYTES = 1_000_000
DIFF_TIMEOUT_SECONDS = 30.0

_STATUS_LETTERS = {
    "A": ChangeType.ADDED,
    "M": ChangeType.MODIFIED,
    "D": ChangeType.DELETED,
    "R": ChangeType.RENAMED,
    "C": ChangeType.COPIED,
    "T": ChangeType.TYPE_CHANGED,
}


@dataclass(frozen=True, slots=True)
class FileDiff:
    """One file of a diff. ``added``/``removed`` are ``None`` for binary files."""

    path: str
    status: ChangeType
    added: int | None
    removed: int | None
    old_path: str | None = None
    binary: bool = False
    sensitive: bool = False
    content_read: bool = False
    # Transient and possibly secret: never persist or log these.
    added_lines: tuple[str, ...] = field(default=(), repr=False)
    removed_lines: tuple[str, ...] = field(default=(), repr=False)
    # Where the added lines sit in the new file (1-based), aligned with
    # ``added_lines`` when no limit was hit.
    added_line_numbers: tuple[int, ...] = field(default=(), repr=False)
    # Identifiers only (function/class names): the definitions that contain
    # changed lines, e.g. "Cart.total". Filled in by
    # :func:`gitgatekeeper.intelligence.context.add_touched_definitions`.
    touched: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DiffSummary:
    files: tuple[FileDiff, ...]

    @property
    def total_added(self) -> int:
        return sum(f.added or 0 for f in self.files)

    @property
    def total_removed(self) -> int:
        return sum(f.removed or 0 for f in self.files)


def parse_name_status(output: str) -> list[tuple[ChangeType, str, str | None]]:
    """Parse ``git diff --name-status -z -M`` into ``(status, path, old_path)``."""
    tokens = output.split("\0")
    entries: list[tuple[ChangeType, str, str | None]] = []
    index = 0
    while index < len(tokens):
        code = tokens[index]
        index += 1
        if not code:
            continue
        status = _STATUS_LETTERS.get(code[0])
        if status is None:
            raise GitError(f"unsupported status {code!r} in staged diff")
        if code[0] in "RC":
            if index + 1 >= len(tokens) or not tokens[index + 1]:
                raise GitError(f"malformed rename record for status {code!r}")
            entries.append((status, tokens[index + 1], tokens[index]))
            index += 2
        else:
            if index >= len(tokens) or not tokens[index]:
                raise GitError(f"missing path for status {code!r}")
            entries.append((status, tokens[index], None))
            index += 1
    return entries


def parse_numstat(output: str) -> dict[str, tuple[int | None, int | None]]:
    """Parse ``git diff --numstat -z -M`` into ``{path: (added, removed)}``.

    Binary files report ``None`` for both counts.
    """
    tokens = output.split("\0")
    stats: dict[str, tuple[int | None, int | None]] = {}
    index = 0
    while index < len(tokens):
        record = tokens[index]
        index += 1
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            raise GitError(f"malformed numstat record: {record!r}")
        added_text, removed_text, path = parts
        if path == "":  # rename or copy: the next two tokens are old and new
            if index + 1 >= len(tokens) or not tokens[index] or not tokens[index + 1]:
                raise GitError("malformed numstat rename record")
            path = tokens[index + 1]
            index += 2
        try:
            added = None if added_text == "-" else int(added_text)
            removed = None if removed_text == "-" else int(removed_text)
        except ValueError:
            raise GitError(f"malformed numstat counts: {record!r}") from None
        stats[path] = (added, removed)
    return stats


def parse_patch_lines(
    patch: str, limit: int = MAX_LINES_PER_FILE
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract added and removed lines from a ``-U0`` patch of a single file."""
    added: list[str] = []
    removed: list[str] = []
    in_hunk = False
    # Not splitlines(): it would also split on characters that can occur in code.
    for line in patch.split("\n"):
        if line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:
            continue
        elif line.startswith("+") and len(added) < limit:
            added.append(line[1:].rstrip("\r"))
        elif line.startswith("-") and len(removed) < limit:
            removed.append(line[1:].rstrip("\r"))
    return tuple(added), tuple(removed)


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def parse_added_line_numbers(patch: str, limit: int = MAX_LINES_PER_FILE) -> list[int]:
    """1-based line numbers, in the new file, of the lines a ``-U0`` patch adds."""
    numbers: list[int] = []
    for line in patch.split("\n"):
        header = _HUNK.match(line)
        if header:
            cursor = int(header.group(1))
            continue
        if line.startswith("+") and not line.startswith("+++"):
            if len(numbers) < limit:
                numbers.append(cursor)
            cursor += 1
    return numbers


def read_staged_text(repo: Path, path: str) -> list[str] | None:
    """Lines of the staged version of ``path`` (None if unavailable or huge)."""
    result = run_git(
        ["cat-file", "blob", f":0:{path}"], cwd=repo, timeout=DIFF_TIMEOUT_SECONDS
    )
    if result.returncode != 0 or len(result.stdout) > MAX_BLOB_BYTES:
        return None
    return result.stdout.split("\n")


def _diff(repo: Path, extra: list[str], paths: Sequence[str]) -> str:
    args = [
        "--literal-pathspecs",
        "diff",
        "--cached",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "-M",
        *extra,
    ]
    if paths:
        args += ["--", *paths]
    result = run_git(args, cwd=repo, timeout=DIFF_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise GitError(
            f"git diff failed in {repo} (exit {result.returncode}): "
            f"{result.stderr.strip()}"
        )
    return result.stdout


def read_staged_diff(
    repo: Path,
    paths: Sequence[str] | None = None,
    *,
    max_content_files: int = MAX_CONTENT_FILES,
    max_lines_per_file: int = MAX_LINES_PER_FILE,
) -> DiffSummary:
    """Summarise what is staged in ``repo`` (optionally limited to ``paths``).

    Only the first ``max_content_files`` text files get their lines read;
    sensitive and binary files never do. Raises :class:`GitError` if Git fails.
    """
    wanted = list(paths or [])
    entries = parse_name_status(_diff(repo, ["--name-status", "-z"], wanted))
    stats = parse_numstat(_diff(repo, ["--numstat", "-z"], wanted))

    files: list[FileDiff] = []
    content_budget = max_content_files
    for status, path, old_path in entries:
        added, removed = stats.get(path, (0, 0))
        binary = added is None
        sensitive = is_sensitive_path(path) or (
            old_path is not None and is_sensitive_path(old_path)
        )
        added_lines: tuple[str, ...] = ()
        removed_lines: tuple[str, ...] = ()
        content_read = False
        line_numbers: tuple[int, ...] = ()
        if not binary and not sensitive and content_budget > 0:
            content_budget -= 1
            targets = [old_path, path] if old_path else [path]
            patch = _diff(repo, ["-U0"], targets)
            added_lines, removed_lines = parse_patch_lines(patch, max_lines_per_file)
            content_read = True
            line_numbers = tuple(parse_added_line_numbers(patch, max_lines_per_file))
        files.append(
            FileDiff(
                path=path,
                status=status,
                added=added,
                removed=removed,
                old_path=old_path,
                binary=binary,
                sensitive=sensitive,
                content_read=content_read,
                added_lines=added_lines,
                removed_lines=removed_lines,
                added_line_numbers=line_numbers,
            )
        )
    return DiffSummary(tuple(files))
