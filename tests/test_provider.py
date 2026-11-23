from __future__ import annotations

import logging

import pytest

from gitgatekeeper.git import ChangeType, DiffSummary
from gitgatekeeper.intelligence import (
    CommitMessage,
    CommitType,
    RuleBasedGenerator,
    generate_commit_message,
)

from .diff_helpers import fd

SUMMARY = DiffSummary((fd("src/a/x.py", ChangeType.ADDED, add=["x"]),))


class Fixed:
    def __init__(self, message: CommitMessage) -> None:
        self.message = message
        self.calls = 0

    def generate(self, summary: DiffSummary) -> CommitMessage:
        self.calls += 1
        return self.message


class Broken:
    def generate(self, summary: DiffSummary) -> CommitMessage:
        raise RuntimeError("model unavailable")


def test_default_uses_rules() -> None:
    assert generate_commit_message(SUMMARY) == RuleBasedGenerator().generate(SUMMARY)


def test_valid_custom_message_is_used_untouched() -> None:
    custom = CommitMessage(CommitType.FEAT, "add the x module", scope="a")
    generator = Fixed(custom)
    assert generate_commit_message(SUMMARY, generator=generator) is custom
    assert generator.calls == 1


def test_raising_generator_falls_back(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        message = generate_commit_message(SUMMARY, generator=Broken())
    assert message.header == "feat: add x"
    assert any("fell back to rules" in r and "raised" in r for r in message.reasons)
    assert "custom message generator failed" in caplog.text


@pytest.mark.parametrize(
    ("subject", "fragment"),
    [("update", "generic"), ("add the thing.", "period"), ("x" * 90, "characters")],
)
def test_invalid_custom_output_falls_back(subject: str, fragment: str) -> None:
    bad = CommitMessage(CommitType.FEAT, subject)
    message = generate_commit_message(SUMMARY, generator=Fixed(bad))
    assert message.header == "feat: add x"
    assert any(fragment in r for r in message.reasons)


def test_valid_custom_body_is_accepted_as_is() -> None:
    class WithBody:
        def generate(self, summary: DiffSummary) -> CommitMessage:
            return CommitMessage(CommitType.FEAT, "add x", body="no blank\nline")

    message = generate_commit_message(SUMMARY, generator=WithBody())
    assert message.body == "no blank\nline" and message.reasons == ()


def test_custom_fallback_generator_is_used() -> None:
    marker = CommitMessage(CommitType.CHORE, "fallback was used")
    message = generate_commit_message(
        SUMMARY, generator=Broken(), fallback=Fixed(marker)
    )
    assert message.subject == "fallback was used"


def test_header_limit_is_enforced_on_custom_output() -> None:
    long = CommitMessage(CommitType.FEAT, "a" * 40)
    message = generate_commit_message(
        SUMMARY, generator=Fixed(long), max_header_length=30
    )
    assert len(message.header) <= 30


def test_empty_summary_still_raises() -> None:
    with pytest.raises(ValueError):
        generate_commit_message(DiffSummary(()))
