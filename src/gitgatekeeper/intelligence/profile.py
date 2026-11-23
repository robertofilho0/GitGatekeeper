"""A local picture of how a project is organised.

The profile answers one question for the message generator: *which part of the
project does this file belong to?* That name becomes the commit scope
(``feat(activity): ...``) and is used to group the commit body.

It is detected from the repository itself (the list of tracked files, read with
``git ls-files``) and can be refined by the user with a ``modules`` block in the
project's YAML configuration. Nothing here uses the network.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from gitgatekeeper.git.repository import GitError, run_git
from gitgatekeeper.intelligence.analysis import is_stylesheet

logger = logging.getLogger(__name__)

MAX_TRACKED_FILES = 50_000
LS_FILES_TIMEOUT_SECONDS = 20.0

# Folders that only say *what kind* of thing lives in them, not *what it is for*.
_GENERIC_DIRS = frozenset(
    {
        "src", "lib", "app", "apps", "tests", "test", "docs", "doc", "public",
        "assets", "static", "resources", "includes", "inc", "source", "sources",
    }
)  # fmt: skip
_ROLE_DIRS = frozenset(
    {
        "http", "controllers", "models", "services", "repositories", "views",
        "templates", "handlers", "middleware", "utils", "helpers", "components",
        "pages", "routes", "entities", "providers", "partials", "layouts",
        "exceptions", "interfaces", "traits", "dto", "dtos",
    }
)  # fmt: skip
_ROLE_WORDS = frozenset(
    {
        "controller", "service", "repository", "model", "manager", "handler",
        "provider", "factory", "middleware", "request", "resource", "command",
        "event", "listener", "job", "policy", "view", "helper", "store",
        "exception", "interface", "trait", "test", "tests", "spec",
    }
)  # fmt: skip
_GENERIC_STEMS = frozenset(
    {"index", "main", "app", "__init__", "__main__", "setup", "conftest", "init"}
)
_MARKERS = {
    "pyproject.toml": "python",
    "setup.py": "python",
    "requirements.txt": "python",
    "composer.json": "php",
    "package.json": "node",
    "go.mod": "go",
    "Cargo.toml": "rust",
    "pom.xml": "java",
    "build.gradle": "java",
    "Gemfile": "ruby",
}
_LANGUAGES = {
    ".py": "Python", ".php": "PHP", ".js": "JavaScript", ".mjs": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".jsx": "JavaScript", ".go": "Go",
    ".rs": "Rust", ".java": "Java", ".kt": "Kotlin", ".rb": "Ruby", ".cs": "C#",
    ".c": "C", ".h": "C", ".cpp": "C++", ".swift": "Swift", ".sh": "Shell",
    ".html": "HTML", ".css": "CSS", ".scss": "CSS", ".vue": "Vue",
    ".svelte": "Svelte",
}  # fmt: skip
_VIEW_SUFFIXES = (
    ".twig", ".blade.php", ".jinja", ".jinja2", ".j2", ".erb", ".hbs", ".vue",
    ".svelte", ".html", ".htm",
)  # fmt: skip
_SLUG_INVALID = re.compile(r"[^a-z0-9._-]+")
_MODULE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def slugify(text: str) -> str | None:
    """CamelCase / snake_case / free text -> a valid commit scope, or ``None``."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", text)
    slug = _SLUG_INVALID.sub("-", spaced.lower().replace("_", "-")).strip("-._")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug if slug and _MODULE_NAME.match(slug) else None


def module_from_filename(path: str) -> str | None:
    """Name a module after its file: ``ActivityService.php`` -> ``activity``."""
    name = PurePosixPath(path).name
    stem = name.split(".", 1)[0]
    if not stem or stem.lower() in _GENERIC_STEMS:
        return None
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+", stem.replace("_", " "))
    if len(words) > 1 and words[-1].lower() in _ROLE_WORDS:
        words = words[:-1]
    return slugify("-".join(w.lower() for w in words))


@dataclass(frozen=True, slots=True)
class ModuleRule:
    """A user-defined module: a name and the paths (prefixes or globs) it owns."""

    name: str
    patterns: tuple[str, ...]

    def matches(self, path: str) -> bool:
        for pattern in self.patterns:
            if any(c in pattern for c in "*?["):
                if fnmatch.fnmatchcase(path, pattern):
                    return True
            else:
                prefix = pattern.rstrip("/")
                if path == prefix or path.startswith(prefix + "/"):
                    return True
        return False


@dataclass(frozen=True, slots=True)
class ProjectProfile:
    languages: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()  # "python", "php", "node", ...
    python_packages: frozenset[str] = field(default_factory=frozenset)
    rules: tuple[ModuleRule, ...] = ()
    tracked_files: int = 0

    def module_for(self, path: str) -> str | None:
        """The module ``path`` belongs to, or ``None`` when it has no clear one."""
        for rule in self.rules:
            if rule.matches(path):
                return rule.name
        pure = PurePosixPath(path)
        dirs = list(pure.parts[:-1])
        if dirs and dirs[0] == "src":
            dirs = dirs[1:]
            if dirs and dirs[0] in self.python_packages:
                dirs = dirs[1:]
        for part in dirs:
            lowered = part.lower()
            if part.startswith("."):
                return None  # tooling folders (.github, .circleci) are not modules
            if lowered in _GENERIC_DIRS:
                continue
            if lowered in _ROLE_DIRS:
                continue
            return slugify(part)
        if is_stylesheet(path):
            return "styles"
        return module_from_filename(path)

    def describe(self) -> dict[str, object]:
        return {
            "languages": list(self.languages),
            "kinds": list(self.kinds),
            "python_packages": sorted(self.python_packages),
            "modules": {r.name: list(r.patterns) for r in self.rules},
            "tracked_files": self.tracked_files,
        }


def build_rules(modules: Mapping[str, Sequence[str]] | None) -> tuple[ModuleRule, ...]:
    return tuple(
        ModuleRule(name, tuple(patterns)) for name, patterns in (modules or {}).items()
    )


def detect_profile(
    repo: Path, modules: Mapping[str, Sequence[str]] | None = None
) -> ProjectProfile:
    """Inspect ``repo`` (read-only) and return its profile.

    Never raises: if Git cannot list the files the profile only carries the
    user's rules.
    """
    rules = build_rules(modules)
    try:
        result = run_git(
            ["ls-files", "-z", "--cached"], cwd=repo, timeout=LS_FILES_TIMEOUT_SECONDS
        )
    except (GitError, OSError):
        return ProjectProfile(rules=rules)
    if result.returncode != 0:
        return ProjectProfile(rules=rules)

    files = [f for f in result.stdout.split("\0") if f][:MAX_TRACKED_FILES]
    counts: Counter[str] = Counter()
    kinds: dict[str, None] = {}
    packages: set[str] = set()
    for path in files:
        pure = PurePosixPath(path)
        language = _LANGUAGES.get(pure.suffix.lower())
        if language:
            counts[language] += 1
        marker = _MARKERS.get(pure.name)
        if marker and len(pure.parts) == 1:
            kinds.setdefault(marker, None)
        if (
            len(pure.parts) == 3
            and pure.parts[0] == "src"
            and pure.name == "__init__.py"
        ):
            packages.add(pure.parts[1])
    return ProjectProfile(
        languages=tuple(name for name, _ in counts.most_common(4)),
        kinds=tuple(kinds),
        python_packages=frozenset(packages),
        rules=rules,
        tracked_files=len(files),
    )
