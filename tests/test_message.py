from __future__ import annotations

import pytest

from gitgatekeeper.intelligence import (
    CommitMessage,
    CommitType,
    Confidence,
    validate_message,
)


def test_header_and_text() -> None:
    message = CommitMessage(CommitType.FEAT, "add thing", scope="git")
    assert message.header == "feat(git): add thing"
    assert message.text == "feat(git): add thing"


def test_header_without_scope_and_with_body() -> None:
    message = CommitMessage(CommitType.DOCS, "add README.md", body="- a\n- b")
    assert message.header == "docs: add README.md"
    assert message.text == "docs: add README.md\n\n- a\n- b"


def test_defaults() -> None:
    message = CommitMessage(CommitType.FIX, "x y")
    assert message.confidence is Confidence.MEDIUM and message.reasons == ()


@pytest.mark.parametrize(
    "text",
    [
        "feat: add parser",
        "fix(core): handle empty input",
        "chore(deps): bump pydantic",
        "refactor(a/b): move helpers",
        "feat!: drop python 3.9",
        "feat: add x\n\n- body line",
        "feat: add x\n\nbody\n\nmore",
    ],
)
def test_valid_messages(text: str) -> None:
    assert validate_message(text) == []


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("", "empty"),
        ("   \n", "empty"),
        ("add parser", "type(scope): subject"),
        ("feat:add parser", "type(scope): subject"),
        ("feat: ", "type(scope): subject"),
        ("Feat: add parser", "type(scope): subject"),
        ("feat(): add parser", "type(scope): subject"),
        ("wip: add parser", "unknown commit type"),
        ("feat: add parser.", "period"),
        ("fix: fix", "generic"),
        ("chore: Update files", "generic"),
        ("feat: " + "x" * 80, "characters"),
        ("feat: add x\nbody right away", "blank line"),
    ],
)
def test_invalid_messages(text: str, fragment: str) -> None:
    problems = validate_message(text)
    assert any(fragment in problem for problem in problems), problems


def test_header_limit_is_configurable() -> None:
    text = "feat: " + "y" * 40
    assert validate_message(text, max_header_length=72) == []
    assert validate_message(text, max_header_length=30)


def test_multiple_problems_are_all_reported() -> None:
    problems = validate_message("wip: update.\nno blank")
    assert len(problems) >= 3
