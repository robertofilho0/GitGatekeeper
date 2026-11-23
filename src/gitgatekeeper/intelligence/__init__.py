"""Commit message intelligence."""

from gitgatekeeper.intelligence.message import (
    CommitMessage,
    CommitType,
    Confidence,
    validate_message,
)
from gitgatekeeper.intelligence.provider import (
    MessageGenerator,
    generate_commit_message,
)
from gitgatekeeper.intelligence.rules import RuleBasedGenerator

__all__ = [
    "CommitMessage",
    "CommitType",
    "Confidence",
    "MessageGenerator",
    "RuleBasedGenerator",
    "generate_commit_message",
    "validate_message",
]
