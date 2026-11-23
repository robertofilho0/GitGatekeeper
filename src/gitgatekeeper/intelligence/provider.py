"""Pluggable message generation with a safe fallback.

A language-model generator can be plugged in later by implementing
:class:`MessageGenerator`. Nothing here requires an external API: without a
custom generator, the rule-based one is used. A custom generator that raises or
returns an invalid or generic message is replaced by the rules, so a flaky or
careless model can never block or pollute a commit.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Protocol

from gitgatekeeper.git.diff import DiffSummary
from gitgatekeeper.intelligence.message import (
    MAX_HEADER_LENGTH,
    CommitMessage,
    validate_message,
)
from gitgatekeeper.intelligence.rules import RuleBasedGenerator

logger = logging.getLogger(__name__)


class MessageGenerator(Protocol):
    def generate(self, summary: DiffSummary) -> CommitMessage: ...


def generate_commit_message(
    summary: DiffSummary,
    *,
    generator: MessageGenerator | None = None,
    fallback: MessageGenerator | None = None,
    max_header_length: int = MAX_HEADER_LENGTH,
) -> CommitMessage:
    """Return a valid commit message for ``summary``.

    ``generator`` is tried first when given; ``fallback`` (default: the
    rule-based generator) is used if it fails or its output is rejected.
    """
    rules = fallback or RuleBasedGenerator(max_header_length=max_header_length)
    if generator is None:
        return rules.generate(summary)

    note: str
    try:
        message = generator.generate(summary)
    except Exception:
        # The generator is foreign code (possibly a network call): contain it.
        logger.warning("custom message generator failed", exc_info=True)
        note = "custom generator raised an error"
    else:
        problems = validate_message(message.text, max_header_length=max_header_length)
        if not problems:
            return message
        logger.warning("rejected generated message: %s", "; ".join(problems))
        note = f"custom generator output rejected: {'; '.join(problems)}"

    fallback_message = rules.generate(summary)
    return replace(
        fallback_message,
        reasons=(*fallback_message.reasons, f"fell back to rules: {note}"),
    )
