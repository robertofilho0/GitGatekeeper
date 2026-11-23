"""Content-based detection of credentials in text about to be committed.

Complements :mod:`gitgatekeeper.git.sensitive`, which only looks at file names. The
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

from gitgatekeeper.git.sensitive import is_env_template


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
)

_URL_CREDENTIALS = re.compile(
    r"\b[a-z][a-z0-9+.-]*://[^\s/:@'\"]+:([^\s/@'\"]{3,})@([^\s/'\"]+)"
)
# Passwords nobody picks for real: the scaffolding values of DB/Redis images.
_STOCK_PASSWORDS = frozenset(
    {"pass", "password", "passwd", "pwd", "secret", "root", "admin", "postgres"}
    | {"mysql", "guest", "test", "user"}
)
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "[::1]"})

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


def _is_local_host(authority: str) -> bool:
    host = authority.lower()
    if not host.startswith("["):
        host = host.split(":", 1)[0]
    else:
        host = host.split("]", 1)[0] + "]"
    return host in _LOCAL_HOSTS or host == "host.docker.internal" or "." not in host


def _benign_url_credentials(path: str, password: str, authority: str) -> bool:
    """Placeholders, stock passwords and local examples in template files."""
    lowered = password.lower()
    if lowered in _STOCK_PASSWORDS or any(h in lowered for h in _PLACEHOLDER_HINTS):
        return True
    return is_env_template(path) and _is_local_host(authority)


def _has_real_url_credentials(path: str, line: str) -> bool:
    return any(
        not _benign_url_credentials(path, m.group(1), m.group(2))
        for m in _URL_CREDENTIALS.finditer(line)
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
    token formats and URL credentials are always checked. URL credentials that
    are placeholders, stock passwords (``postgres``, ``password``...) or local
    examples inside ``.env.example``-style files do not count.
    """
    lines = list(lines)
    known = len(numbers) == len(lines)
    found: dict[str, int | None] = {}
    for index, line in enumerate(lines):
        where = numbers[index] if known else None
        for name, pattern in _TOKEN_RULES:
            if name not in found and pattern.search(line):
                found[name] = where
        if "credentials-in-url" not in found and _has_real_url_credentials(path, line):
            found["credentials-in-url"] = where
        if not allow_hardcoded and "hardcoded-secret" not in found:
            for match in _ASSIGNMENT.finditer(line):
                if _looks_like_secret(match.group(1)):
                    found["hardcoded-secret"] = where
                    break
    return [SecretFinding(path, rule, line) for rule, line in found.items()]
