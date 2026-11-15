"""Commit message intelligence."""

from gitpilot.intelligence.message import (
    CommitMessage,
    CommitType,
    Confidence,
    validate_message,
)
from gitpilot.intelligence.provider import MessageGenerator, generate_commit_message
from gitpilot.intelligence.rules import RuleBasedGenerator

__all__ = [
    "CommitMessage",
    "CommitType",
    "Confidence",
    "MessageGenerator",
    "RuleBasedGenerator",
    "generate_commit_message",
    "validate_message",
]
