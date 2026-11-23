"""Find Git repositories under a few folders, read-only.

Used by ``gitgatekeeper init``. Nothing here writes to a repository, follows
symbolic links or looks outside the folders it is given.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from gitgatekeeper.git.repository import GitError, run_git

# Folders where people usually keep code, tried in this order under $HOME.
COMMON_ROOTS = (
    "Projetos",
    "Projects",
    "projects",
    "projetos",
    "dev",
    "code",
    "src",
    "repos",
    "workspace",
    "Agents",
)

# Never worth descending into: dependencies, caches and build output.
_SKIP_DIRS = frozenset(
    {
        "node_modules",
        "venv",
        "env",
        "__pycache__",
        "site-packages",
        "target",
        "dist",
        "build",
        "vendor",
        "snap",
    }
)

DEFAULT_DEPTH = 3
MAX_REPOSITORIES = 500


@dataclass(frozen=True)
class Discovered:
    """A repository found on disk."""

    path: Path
    branch: str | None
    remote: str | None

    @property
    def name(self) -> str:
        return self.path.name


def default_roots(home: Path | None = None) -> list[Path]:
    """The usual code folders that exist under ``home``."""
    base = home if home is not None else Path.home()
    return [base / name for name in COMMON_ROOTS if (base / name).is_dir()]


def discover(
    roots: Iterable[Path],
    *,
    depth: int = DEFAULT_DEPTH,
    limit: int = MAX_REPOSITORIES,
) -> list[Discovered]:
    """Return the repositories found under ``roots``, sorted by path.

    A folder holding ``.git`` is a repository; its inside is not searched, so
    nested repositories and submodules are not listed separately. Hidden
    folders, dependency folders and symbolic links are skipped. The search
    stops at ``limit`` repositories.
    """
    found: dict[Path, Discovered] = {}
    for root in roots:
        top = root.expanduser().resolve()
        if not top.is_dir():
            continue
        for repo in _walk(top, depth):
            if repo in found:
                continue
            found[repo] = _describe(repo)
            if len(found) >= limit:
                return sorted(found.values(), key=lambda item: str(item.path))
    return sorted(found.values(), key=lambda item: str(item.path))


def _walk(top: Path, depth: int) -> Iterable[Path]:
    pending = [(top, 0)]
    while pending:
        current, level = pending.pop()
        if (current / ".git").exists():
            yield current
            continue
        if level >= depth:
            continue
        try:
            entries = sorted(os.scandir(current), key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in reversed(entries):
            name = entry.name
            if name.startswith(".") or name in _SKIP_DIRS:
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    pending.append((Path(entry.path), level + 1))
            except OSError:
                continue


def _describe(repo: Path) -> Discovered:
    branch = _git_line(repo, ["branch", "--show-current"])
    remote = _git_line(repo, ["config", "--get", "remote.origin.url"])
    return Discovered(path=repo, branch=branch, remote=_strip_credentials(remote))


def _git_line(repo: Path, args: list[str]) -> str | None:
    try:
        result = run_git(args, cwd=repo, timeout=10)
    except GitError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _strip_credentials(url: str | None) -> str | None:
    """Remove ``user:password@`` from an https remote before it is displayed."""
    if not url or "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    authority, sep, tail = rest.partition("/")
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    return f"{scheme}://{authority}{sep}{tail}"


def parse_selection(text: str, count: int) -> list[int]:
    """Turn ``"1,3,5-7"``, ``"all"`` or ``"none"`` into 0-based indexes.

    An empty answer means all. Raises ``ValueError`` on anything else.
    """
    answer = text.strip().lower()
    if answer in ("", "a", "all", "todos", "t"):
        return list(range(count))
    if answer in ("n", "none", "nenhum", "0"):
        return []
    chosen: set[int] = set()
    for part in answer.replace(" ", "").split(","):
        if not part:
            continue
        low, dash, high = part.partition("-")
        try:
            first = int(low)
            last = int(high) if dash else first
        except ValueError:
            raise ValueError(f"not a number or range: {part!r}") from None
        if first > last:
            raise ValueError(f"empty range: {part!r}")
        if first < 1 or last > count:
            raise ValueError(f"out of range 1-{count}: {part!r}")
        chosen.update(range(first - 1, last))
    return sorted(chosen)
