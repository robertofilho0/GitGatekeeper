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
from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SecretFinding:
    path: str
    rule: str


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


def scan_lines(path: str, lines: Iterable[str]) -> list[SecretFinding]:
    """Return at most one finding per rule for ``lines`` of file ``path``."""
    rules: list[str] = []
    for line in lines:
        for name, pattern in _TOKEN_RULES:
            if name not in rules and pattern.search(line):
                rules.append(name)
        if "hardcoded-secret" not in rules:
            for match in _ASSIGNMENT.finditer(line):
                if _looks_like_secret(match.group(1)):
                    rules.append("hardcoded-secret")
                    break
    return [SecretFinding(path, rule) for rule in rules]
