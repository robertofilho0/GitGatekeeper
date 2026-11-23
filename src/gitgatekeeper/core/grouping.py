"""Split one set of changed files into coherent groups, one commit per group.

Pure and local: it only looks at paths. A module's code and its tests travel
together (a feature and its tests are one logical change); documentation and
build/configuration files each get their own commit.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from fnmatch import fnmatch
from pathlib import PurePosixPath

from gitgatekeeper.intelligence.analysis import FileCategory, categorize

MAX_GROUPS = 6

_DOC_SUFFIXES = {".md", ".rst", ".adoc", ".txt"}
_DOC_DIRS = {"docs", "doc"}
_DOC_NAMES = {"readme", "changelog", "license", "contributing", "authors"}
_CONFIG_SUFFIXES = {".yaml", ".yml", ".toml", ".ini", ".cfg", ".lock", ".conf"}
_CONFIG_NAMES = {
    "dockerfile",
    "makefile",
    "package.json",
    "composer.json",
    "requirements.txt",
    ".gitignore",
    ".editorconfig",
    ".gitattributes",
}
_CONFIG_PATTERNS = (
    "requirements*.txt",
    "docker-compose*",
    ".env.example",
    "*.config.js",
    "*.config.cjs",
    "*.config.mjs",
    "*.config.ts",
    "tsconfig*.json",
)

ModuleOf = Callable[[str], str | None]

PLACEHOLDERS = frozenset({".gitkeep", ".keep"})

_TEST_DIRS = {"tests", "test", "spec", "specs", "__tests__"}
_TEST_NAME = re.compile(r"(?:^test[_.-]|[a-z0-9]Test$|[_.-]tests?$|\.spec$)")
_DATABASE_DIRS = {"database", "migrations", "db"}
# Order of the coarse commits: schema first, then code, tests, docs, config.
_COARSE_ORDER = ("database", "code", "tests", "docs", "config")


def coarse_kind(path: str) -> str:
    """A broad area: ``database``, ``code``, ``tests``, ``docs`` or ``config``."""
    kind = kind_of(path)
    if kind != "code":
        return kind
    pure = PurePosixPath(path)
    parts = {p.lower() for p in pure.parts[:-1]}
    if parts & _TEST_DIRS or _TEST_NAME.search(pure.stem):
        return "tests"
    if parts & _DATABASE_DIRS or pure.suffix.lower() == ".sql":
        return "database"
    return "code"


def kind_of(path: str) -> str:
    """``docs``, ``config`` or ``code`` (tests count as code of their module)."""
    pure = PurePosixPath(path)
    name = pure.name.lower()
    parts = {p.lower() for p in pure.parts[:-1]}
    if parts & {".github", ".circleci", ".gitlab"}:
        return "config"
    if name in _CONFIG_NAMES or any(fnmatch(name, p) for p in _CONFIG_PATTERNS):
        return "config"
    if pure.suffix.lower() in _DOC_SUFFIXES and (
        parts & _DOC_DIRS or pure.stem.lower() in _DOC_NAMES or pure.suffix != ".txt"
    ):
        return "docs"
    if pure.suffix.lower() in _CONFIG_SUFFIXES:
        return "config"
    # The analyzer knows more (lock files, CI, build files, anything under docs/).
    category = categorize(path)
    if category in (FileCategory.CI, FileCategory.BUILD, FileCategory.CONFIG):
        return "config"
    if category is FileCategory.DOCS and pure.suffix.lower() != ".txt":
        return "docs"
    return "code"


def group_paths(
    paths: Sequence[str], module_of: ModuleOf, *, max_groups: int = MAX_GROUPS
) -> list[tuple[str, ...]]:
    """Group ``paths``; returns a single group when splitting is not worthwhile.

    Placeholder files (``.gitkeep``) never form a commit of their own: they join
    the biggest group, since they only exist to support the other changes.
    """
    ordered = sorted(paths)
    placeholders = [p for p in ordered if PurePosixPath(p).name in PLACEHOLDERS]
    real = [p for p in ordered if p not in placeholders]
    groups = _group_real(real, module_of, max_groups)
    if not placeholders:
        return groups
    if not groups:
        return [tuple(ordered)]
    biggest = max(range(len(groups)), key=lambda i: (len(groups[i]), -i))
    groups[biggest] = tuple(sorted((*groups[biggest], *placeholders)))
    return groups


def _group_real(
    ordered: list[str], module_of: ModuleOf, max_groups: int
) -> list[tuple[str, ...]]:
    code: dict[str, list[str]] = {}
    docs: list[str] = []
    config: list[str] = []
    for path in ordered:
        kind = kind_of(path)
        if kind == "docs":
            docs.append(path)
        elif kind == "config":
            config.append(path)
        else:
            code.setdefault(module_of(path) or "", []).append(path)
    groups = [tuple(code[key]) for key in sorted(code)]
    groups += [tuple(g) for g in (docs, config) if g]
    if len(groups) > max_groups:
        # Too fine-grained (e.g. layered folders where every model is a "module"):
        # fall back to broad areas instead of one catch-all commit.
        coarse: dict[str, list[str]] = {}
        for path in ordered:
            coarse.setdefault(coarse_kind(path), []).append(path)
        groups = [tuple(coarse[k]) for k in _COARSE_ORDER if k in coarse]
    if len(groups) <= 1:
        return [tuple(ordered)] if ordered else []
    return groups
