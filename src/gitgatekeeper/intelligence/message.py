"""Commit message model and Conventional Commits validation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

MAX_HEADER_LENGTH = 72


class CommitType(StrEnum):
    FEAT = "feat"
    FIX = "fix"
    REFACTOR = "refactor"
    DOCS = "docs"
    TEST = "test"
    CHORE = "chore"
    PERF = "perf"
    STYLE = "style"
    BUILD = "build"
    CI = "ci"


class Confidence(StrEnum):
    """How much the evidence supports the chosen commit *type*."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


@dataclass(frozen=True, slots=True)
class CommitMessage:
    type: CommitType
    subject: str
    scope: str | None = None
    body: str = ""
    confidence: Confidence = Confidence.MEDIUM
    reasons: tuple[str, ...] = ()  # why the generator decided what it did

    @property
    def header(self) -> str:
        scope = f"({self.scope})" if self.scope else ""
        return f"{self.type.value}{scope}: {self.subject}"

    @property
    def text(self) -> str:
        """The full message, ready to pass to ``git commit``."""
        return f"{self.header}\n\n{self.body}" if self.body else self.header


_HEADER = re.compile(
    r"^(?P<type>[a-z]+)(?:\((?P<scope>[a-z0-9][a-z0-9._/-]*)\))?!?: (?P<subject>\S.*)$"
)

GENERIC_SUBJECTS = frozenset(
    {
        "update",
        "updates",
        "update file",
        "update files",
        "update code",
        "change",
        "changes",
        "misc",
        "stuff",
        "wip",
        "fix",
        "fixes",
        "fix bug",
        "fix bugs",
        "fix issue",
        "fix issues",
        "improvements",
        "minor changes",
        "various changes",
        "cleanup",
        "refactor",
        "refactoring",
    }
)


def validate_message(
    text: str, *, max_header_length: int = MAX_HEADER_LENGTH
) -> list[str]:
    """Return the problems found in ``text``; an empty list means it is valid.

    Used on messages from any generator, in particular future language-model
    ones, before they are allowed anywhere near a commit.
    """
    if not text.strip():
        return ["message is empty"]

    lines = text.split("\n")
    header = lines[0]
    problems: list[str] = []

    match = _HEADER.match(header)
    if match is None:
        problems.append("header must look like 'type(scope): subject'")
    else:
        if match["type"] not in {t.value for t in CommitType}:
            problems.append(f"unknown commit type {match['type']!r}")
        subject = match["subject"]
        if subject.endswith("."):
            problems.append("subject must not end with a period")
        if subject.strip().lower() in GENERIC_SUBJECTS:
            problems.append(f"subject is too generic: {subject!r}")
    if len(header) > max_header_length:
        problems.append(
            f"header is {len(header)} characters (limit {max_header_length})"
        )
    if len(lines) > 1 and lines[1].strip():
        problems.append("a blank line must separate the header from the body")
    return problems
