"""Evidence extraction from file paths and diff lines.

Everything here is a pure function over strings. Nothing returned contains
diff *content* beyond identifiers (function and class names) and yes/no
answers, so results are safe to put in a commit message.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath


class FileCategory(StrEnum):
    SOURCE = "source"
    TEST = "test"
    DOCS = "docs"
    CI = "ci"
    BUILD = "build"
    CONFIG = "config"


_CI_NAMES = frozenset(
    {
        ".gitlab-ci.yml",
        ".travis.yml",
        "jenkinsfile",
        "azure-pipelines.yml",
        "bitbucket-pipelines.yml",
    }
)
_CI_DIRS = (".github/workflows", ".github/actions", ".circleci")
_TEST_DIRS = frozenset({"tests", "test", "__tests__", "spec", "specs"})
_TEST_NAME = re.compile(
    r"^(test_.*\.py|.*_test\.(py|go|rs)|.*\.(test|spec)\.[a-z]+|conftest\.py)$"
)
_BUILD_NAMES = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "manifest.in",
        "pipfile",
        "pipfile.lock",
        "poetry.lock",
        "uv.lock",
        "package.json",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "cargo.toml",
        "cargo.lock",
        "go.mod",
        "go.sum",
        "pom.xml",
        "makefile",
        "cmakelists.txt",
        ".dockerignore",
    }
)
_BUILD_PATTERN = re.compile(
    r"^(requirements.*\.txt|build\.gradle.*|dockerfile.*|docker-compose.*\.ya?ml)$"
)
_DOC_SUFFIXES = (".md", ".rst", ".adoc")
_DOC_DIRS = frozenset({"docs", "doc"})
_DOC_STEMS = ("readme", "changelog", "license", "contributing", "authors", "notice")
_CONFIG_NAMES = frozenset(
    {".gitignore", ".gitattributes", ".editorconfig", ".pre-commit-config.yaml"}
)
_CONFIG_SUFFIXES = (".yaml", ".yml", ".toml", ".ini", ".cfg", ".json")


def categorize(path: str) -> FileCategory:
    """Classify a POSIX relative path by what kind of file it is."""
    pure = PurePosixPath(path)
    name = pure.name.lower()
    parts = [p.lower() for p in pure.parts[:-1]]
    posix = pure.as_posix().lower()

    if name in _CI_NAMES or any(posix.startswith(d + "/") for d in _CI_DIRS):
        return FileCategory.CI
    if _TEST_DIRS.intersection(parts) or _TEST_NAME.match(name):
        return FileCategory.TEST
    if name in _BUILD_NAMES or _BUILD_PATTERN.match(name):
        return FileCategory.BUILD
    if (
        name.endswith(_DOC_SUFFIXES)
        or _DOC_DIRS.intersection(parts)
        or name.startswith(_DOC_STEMS)
    ):
        return FileCategory.DOCS
    if (
        name in _CONFIG_NAMES
        or name.startswith(".env")
        or name.endswith(_CONFIG_SUFFIXES)
    ):
        return FileCategory.CONFIG
    return FileCategory.SOURCE


@dataclass(frozen=True, slots=True)
class Definition:
    kind: str  # "function", "class" or "type"
    name: str
    indent: int

    @property
    def is_public(self) -> bool:
        return not self.name.startswith("_")


_DEFINITION_PATTERNS = (
    ("function", re.compile(r"^(\s*)(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")),
    ("class", re.compile(r"^(\s*)class\s+([A-Za-z_]\w*)\s*[(:]")),
    (
        "function",
        re.compile(
            r"^(\s*)(?:export\s+)?(?:default\s+)?(?:async\s+)?"
            r"function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\("
        ),
    ),
    (
        "class",
        re.compile(
            r"^(\s*)(?:export\s+)?(?:default\s+)?(?:abstract\s+)?"
            r"class\s+([A-Za-z_$][\w$]*)"
        ),
    ),
    (
        "function",
        re.compile(
            r"^(\s*)(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?"
            r"(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
        ),
    ),
    ("function", re.compile(r"^(\s*)func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(")),
    ("type", re.compile(r"^(\s*)type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")),
    (
        "function",
        re.compile(r"^(\s*)(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"),
    ),
    (
        "type",
        re.compile(
            r"^(\s*)(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)"
        ),
    ),
)


def extract_definitions(lines: Iterable[str]) -> list[Definition]:
    """Find function/class/type definitions (Python, JS/TS, Go, Rust).

    Each name is reported once, in order of appearance.
    """
    found: dict[str, Definition] = {}
    for line in lines:
        for kind, pattern in _DEFINITION_PATTERNS:
            match = pattern.match(line)
            if match:
                name = match.group(2)
                found.setdefault(
                    name, Definition(kind, name, len(match.group(1).expandtabs(4)))
                )
                break
    return list(found.values())


FIX_PATTERN = re.compile(
    r"\b(fix(?:es|ed)?|bugs?|crash(?:es)?|race condition|regression|workaround"
    r"|off-by-one|leaks?)\b",
    re.IGNORECASE,
)
PERF_PATTERN = re.compile(
    r"\b(optimi[sz]\w*|performance|speed ?up|faster|memoi[sz]\w*|lru_cache"
    r"|vectori[sz]\w*)\b",
    re.IGNORECASE,
)


def has_signal(lines: Iterable[str], pattern: re.Pattern[str]) -> bool:
    return any(pattern.search(line) for line in lines)


def _squash(lines: Iterable[str]) -> str:
    return "".join("".join(line.split()) for line in lines)


def is_formatting_only(added: Iterable[str], removed: Iterable[str]) -> bool:
    """True if the change only moves whitespace (indentation, wrapping, blanks)."""
    added, removed = tuple(added), tuple(removed)
    return bool(added or removed) and _squash(added) == _squash(removed)
