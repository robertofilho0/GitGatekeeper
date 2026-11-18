"""Content-based detection of credentials in text about to be committed.

Complements :mod:`gitpilot.git.sensitive`, which only looks at file names. The
rules are deliberately narrow (well-known token formats plus quoted hard-coded
assignments) so that a hit is worth stopping for; they are not a replacement for
a dedicated scanner.

A finding names the file and the rule that matched. It never carries the
matched text, so it is always safe to log.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SecretFinding:
    path: str
    rule: str
    line: int | None = None  # line number in the new file; never the content

    def describe(self) -> str:
        """``path:line (rule)``: where to look, never what was matched."""
        place = f"{self.path}:{self.line}" if self.line else self.path
        return f"{place} ({self.rule})"


_TOKEN_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private-key",
        re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
    ),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "github-token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
    ),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("stripe-key", re.compile(r"\b[sr]k_live_[0-9A-Za-z]{16,}")),
    (
        "credentials-in-url",
        re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@'\"]+:[^\s/@'\"]{3,}@[^\s/'\"]+"),
    ),
)

_ASSIGNMENT = re.compile(
    r"""\b[\w.-]*(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key"""
    r"""|auth[_-]?token|token)\b["']?\s*[:=]\s*["']([^"'\s]{8,})["']""",
    re.IGNORECASE,
)
_PLACEHOLDER_HINTS = (
    "example",
    "changeme",
    "change-me",
    "change_me",
    "your",
    "placeholder",
    "dummy",
    "sample",
    "xxxx",
    "****",
    "<",
    ">",
    "${",
    "{{",
    "%(",
    "environ",
    "getenv",
)


def _looks_like_secret(value: str) -> bool:
    lowered = value.lower()
    if any(hint in lowered for hint in _PLACEHOLDER_HINTS):
        return False
    if len(set(value)) <= 2:  # "aaaaaaaa", "12121212"
        return False
    has_letter = any(c.isalpha() for c in value)
    has_digit = any(c.isdigit() for c in value)
    return (has_letter and has_digit) or len(value) >= 24


def scan_lines(
    path: str,
    lines: Iterable[str],
    numbers: Sequence[int] = (),
    *,
    allow_hardcoded: bool = False,
) -> list[SecretFinding]:
    """Return at most one finding per rule for ``lines`` of file ``path``.

    ``numbers`` optionally gives each line's number in the new file, so a
    finding can say where to look. ``allow_hardcoded`` switches off the
    ``password = "..."`` heuristic only (for files known to hold examples);
    token formats and URL credentials are always checked.
    """
    lines = list(lines)
    known = len(numbers) == len(lines)
    found: dict[str, int | None] = {}
    for index, line in enumerate(lines):
        where = numbers[index] if known else None
        for name, pattern in _TOKEN_RULES:
            if name not in found and pattern.search(line):
                found[name] = where
        if not allow_hardcoded and "hardcoded-secret" not in found:
            for match in _ASSIGNMENT.finditer(line):
                if _looks_like_secret(match.group(1)):
                    found["hardcoded-secret"] = where
                    break
    return [SecretFinding(path, rule, line) for rule, line in found.items()]
