"""Split one set of changed files into coherent groups, one commit per group.

Pure and local: it only looks at paths. A module's code and its tests travel
together (a feature and its tests are one logical change); documentation and
build/configuration files each get their own commit.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from fnmatch import fnmatch
from pathlib import PurePosixPath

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
_CONFIG_PATTERNS = ("requirements*.txt", "docker-compose*", ".env.example")

ModuleOf = Callable[[str], str | None]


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
    return "code"


def group_paths(
    paths: Sequence[str], module_of: ModuleOf, *, max_groups: int = MAX_GROUPS
) -> list[tuple[str, ...]]:
    """Group ``paths``; returns a single group when splitting is not worthwhile."""
    ordered = sorted(paths)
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
    if len(groups) <= 1 or len(groups) > max_groups:
        return [tuple(ordered)] if ordered else []
    return groups
