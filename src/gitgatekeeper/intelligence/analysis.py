"""Evidence extraction from file paths and diff lines.

Everything here is a pure function over strings. Nothing returned contains
diff *content* beyond identifiers (function and class names) and yes/no
answers, so results are safe to put in a commit message.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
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
        "pnpm-workspace.yaml",
        "bun.lock",
        "bun.lockb",
        "composer.json",
        "composer.lock",
        "gemfile",
        "gemfile.lock",
        "mix.exs",
        "mix.lock",
        "pubspec.yaml",
        "pubspec.lock",
        "build.sbt",
        "package.swift",
        "package.resolved",
        "podfile",
        "podfile.lock",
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
# Tool configuration written in code: vite.config.ts, .eslintrc.cjs, .prettierrc...
_TOOL_CONFIG = re.compile(
    r"^(?:[\w-]+\.config\.[cm]?[jt]s"
    r"|\.(?:eslintrc|prettierrc|stylelintrc|babelrc|npmrc|nvmrc|browserslistrc)(?:\.\w+)?"
    r"|(?:ts|js)config(?:\.[\w-]+)?\.json)$"
)
_CONFIG_NAMES = frozenset(
    {".gitignore", ".gitattributes", ".editorconfig", ".pre-commit-config.yaml"}
)
_CONFIG_SUFFIXES = (
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".json",
    ".conf",
    ".cnf",
    ".properties",
    ".service",
)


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
        or _TOOL_CONFIG.match(name)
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
    # PHP: methods with modifiers, and classes/interfaces/traits/enums.
    (
        "function",
        re.compile(
            r"^(\s*)(?:(?:public|protected|private|static|final|abstract)\s+)*"
            r"function\s+&?([A-Za-z_]\w*)\s*\("
        ),
    ),
    (
        "class",
        re.compile(
            r"^(\s*)(?:(?:final|abstract|readonly)\s+)*"
            r"(?:class|interface|trait|enum)\s+([A-Za-z_]\w*)"
        ),
    ),
)


def match_definition(line: str) -> Definition | None:
    for kind, pattern in _DEFINITION_PATTERNS:
        match = pattern.match(line)
        if match:
            return Definition(kind, match.group(2), len(match.group(1).expandtabs(4)))
    return None


def enclosing_definitions(
    source_lines: Sequence[str], changed: Iterable[int]
) -> list[str]:
    """Names of the definitions that contain the 1-based ``changed`` line numbers.

    Works for any language whose nesting follows indentation: for each changed
    line the nearest definition above it with a smaller indent is its owner (a
    class around a method is reported as ``Class.method``). A line that is
    itself a definition counts as that definition. Order of first appearance,
    no duplicates.
    """
    marks: list[tuple[int, Definition]] = []
    for number, text in enumerate(source_lines, start=1):
        definition = match_definition(text)
        if definition is not None:
            marks.append((number, definition))

    found: dict[str, None] = {}
    for line_number in changed:
        if not 1 <= line_number <= len(source_lines):
            continue
        text = source_lines[line_number - 1]
        if not text.strip():
            continue
        indent = len(text) - len(text.lstrip(" \t"))
        indent = len(text[:indent].expandtabs(4))
        chain: list[str] = []
        limit = indent
        for number, definition in reversed(marks):
            if number > line_number:
                continue
            if number == line_number:
                chain.append(definition.name)
                limit = definition.indent
                continue
            if definition.indent < limit:
                chain.append(definition.name)
                limit = definition.indent
                if limit == 0:
                    break
        if chain:
            found.setdefault(".".join(reversed(chain[:2])), None)
    return list(found)


_CSS_CLASS = re.compile(r"\.([A-Za-z_][\w-]*)")
_CSS_EXTENSIONS = (".css", ".scss", ".sass", ".less")


def is_stylesheet(path: str) -> bool:
    return path.lower().endswith(_CSS_EXTENSIONS)


def extract_css_names(lines: Iterable[str]) -> list[str]:
    """Class names used as selectors (``.heatmap-cell {``), in order, once each."""
    names: dict[str, None] = {}
    for line in lines:
        head, brace, _ = line.partition("{")
        if brace and not head.lstrip().startswith(("/*", "//", "@")):
            for match in _CSS_CLASS.finditer(head):
                names.setdefault(match.group(1), None)
    return list(names)


_HEADING = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_MAX_HEADING_LENGTH = 50


def extract_headings(lines: Iterable[str], min_level: int = 2) -> list[str]:
    """Markdown headings of at least ``min_level`` (``##``), skipping code fences.

    Level 1 is normally the document title, which says nothing about a change.
    """
    headings: dict[str, None] = {}
    fenced = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        match = _HEADING.match(line)
        if match and len(match.group(1)) >= min_level:
            text = re.sub(r"[`*_\[\]]", "", match.group(2)).strip()
            text = re.sub(r"\s+", " ", text)
            if text and not any(unicodedata.category(c) == "Cc" for c in text):
                headings.setdefault(text[:_MAX_HEADING_LENGTH].rstrip(), None)
    return list(headings)


def extract_definitions(lines: Iterable[str]) -> list[Definition]:
    """Find function/class/type definitions (Python, JS/TS, Go, Rust).

    Each name is reported once, in order of appearance.
    """
    found: dict[str, Definition] = {}
    for line in lines:
        definition = match_definition(line)
        if definition is not None:
            found.setdefault(definition.name, definition)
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


_COMMENT_LINE = re.compile(r"^\s*(?:#|//|/\*|\*(?:\s|/|$)|<!--)")
_BLOCK_COMMENT_ONLY = re.compile(r"^\s*(?:/\*|\*(?:\s|/|$)|<!--)")
_BLOCK_COMMENT_SUFFIXES = (".css", ".scss", ".sass", ".less")


def is_comment_only(path: str, added: Iterable[str], removed: Iterable[str]) -> bool:
    """True if every non-blank changed line is a comment (``#``, ``//``, ``/* */``).

    Stylesheets only count ``/* */``, because ``#id {`` is a selector there.
    """
    pattern = (
        _BLOCK_COMMENT_ONLY
        if path.lower().endswith(_BLOCK_COMMENT_SUFFIXES)
        else _COMMENT_LINE
    )
    changed = [line for line in (*added, *removed) if line.strip()]
    return bool(changed) and all(pattern.match(line) for line in changed)


def _squash(lines: Iterable[str]) -> str:
    return "".join("".join(line.split()) for line in lines)


def is_formatting_only(added: Iterable[str], removed: Iterable[str]) -> bool:
    """True if the change only moves whitespace (indentation, wrapping, blanks)."""
    added, removed = tuple(added), tuple(removed)
    return bool(added or removed) and _squash(added) == _squash(removed)
