from __future__ import annotations

import re

import pytest

from gitgatekeeper.git import ChangeType, DiffSummary, FileDiff
from gitgatekeeper.intelligence import (
    CommitType,
    Confidence,
    RuleBasedGenerator,
    validate_message,
)
from gitgatekeeper.intelligence.rules import derive_scope

from .diff_helpers import fd

A, M, D, R = (
    ChangeType.ADDED,
    ChangeType.MODIFIED,
    ChangeType.DELETED,
    ChangeType.RENAMED,
)


def gen(*files: FileDiff, **options: object):
    return RuleBasedGenerator(**options).generate(DiffSummary(tuple(files)))  # type: ignore[arg-type]


def test_empty_diff_is_an_error() -> None:
    with pytest.raises(ValueError, match="empty"):
        RuleBasedGenerator().generate(DiffSummary(()))


# -- non-source ---------------------------------------------------------------
def test_docs_only() -> None:
    m = gen(fd("README.md", A, add=["# hi"]))
    assert (m.type, m.confidence) == (CommitType.DOCS, Confidence.HIGH)
    assert m.header == "docs: add README.md"


def test_tests_only() -> None:
    m = gen(fd("tests/test_analyzer.py", A, add=["def test_x(): pass"]))
    assert m.type is CommitType.TEST
    assert m.subject == "add analyzer tests"


def test_ci_only() -> None:
    m = gen(fd(".github/workflows/ci.yml", M, add=["a"], rem=["b"]))
    assert m.type is CommitType.CI and m.confidence is Confidence.HIGH


def test_build_only() -> None:
    m = gen(fd("pyproject.toml", M, add=["a"], rem=["b"]))
    assert m.type is CommitType.BUILD
    assert m.subject == "update pyproject.toml"


def test_config_only() -> None:
    m = gen(fd(".gitignore", M, add=["data/"]))
    assert m.type is CommitType.CHORE


def test_mixed_non_source_goes_to_heaviest_category() -> None:
    m = gen(
        fd("README.md", M, add=["x"]),
        fd("tests/test_a.py", M, add=["l"] * 30),
    )
    assert m.type is CommitType.TEST and m.confidence is Confidence.MEDIUM
    assert "weigh most" in m.reasons[0]


def test_mixed_non_source_tie_prefers_build() -> None:
    m = gen(fd("README.md", M, add=["x"]), fd("pyproject.toml", M, add=["y"]))
    assert m.type is CommitType.BUILD


# -- source -------------------------------------------------------------------
def test_new_source_file_is_feat() -> None:
    m = gen(fd("src/gitgatekeeper/git/diff.py", A, add=["x = 1"]))
    assert (m.type, m.confidence) == (CommitType.FEAT, Confidence.HIGH)
    assert m.header == "feat(git): add diff"


def test_new_public_definition_in_existing_file_is_feat() -> None:
    m = gen(
        fd("src/gitgatekeeper/git/analyzer.py", M, add=["def detect_operations(r):"])
    )
    assert (m.type, m.confidence) == (CommitType.FEAT, Confidence.MEDIUM)
    assert m.subject == "add detect_operations"


def test_private_definition_alone_is_not_feat() -> None:
    m = gen(fd("src/a/mod.py", M, add=["def _helper():", "    return 1"]))
    assert m.type is not CommitType.FEAT or m.confidence is Confidence.LOW


def test_redefined_name_is_not_new() -> None:
    m = gen(
        fd(
            "src/a/mod.py",
            M,
            add=["def run(x, y):"],
            rem=["def run(x):"],
        )
    )
    assert m.confidence is Confidence.LOW


def test_fix_keyword() -> None:
    m = gen(fd("src/a/mod.py", M, add=["# fix crash on empty input"], rem=["x"]))
    assert m.type is CommitType.FIX and m.confidence is Confidence.MEDIUM
    assert m.subject == "update mod"


def test_perf_keyword() -> None:
    m = gen(fd("src/a/mod.py", M, add=["@lru_cache"], rem=["y"]))
    assert m.type is CommitType.PERF


def test_fix_beats_perf_and_new_definition() -> None:
    m = gen(
        fd(
            "src/a/mod.py",
            M,
            add=["def public():", "# fix bug", "# optimize"],
        )
    )
    assert m.type is CommitType.FIX


def test_whitespace_only_is_style() -> None:
    m = gen(fd("src/a/mod.py", M, add=["    x = 1"], rem=["x = 1"]))
    assert (m.type, m.confidence) == (CommitType.STYLE, Confidence.HIGH)


def test_rename_only_same_basename_is_move() -> None:
    m = gen(fd("src/a/new/x.py", R, old_path="src/a/old/x.py"))
    assert m.type is CommitType.REFACTOR and m.confidence is Confidence.HIGH
    assert m.subject == "move x.py"


def test_rename_only_different_basename() -> None:
    m = gen(fd("src/a/y.py", R, old_path="src/a/x.py"))
    assert m.subject == "rename x.py to y.py"


def test_rename_with_edits_is_not_rename_only() -> None:
    m = gen(fd("src/a/y.py", R, old_path="src/a/x.py", add=["z"], rem=["w"]))
    assert not m.subject.startswith(("rename", "move"))


def test_delete_only() -> None:
    m = gen(fd("src/a/old.py", D, rem=["a", "b"]))
    assert m.type is CommitType.REFACTOR and m.subject == "remove old"


def test_unreadable_content_falls_back_with_low_confidence() -> None:
    m = gen(fd("src/a/mod.py", M, add=["x"], content=False))
    assert m.confidence is Confidence.LOW
    assert any("not available" in r for r in m.reasons)


def test_binary_source_modification_does_not_crash() -> None:
    m = gen(fd("src/a/blob.dat", M, binary=True))
    assert m.confidence in set(Confidence)


def test_no_evidence_fallback_is_low() -> None:
    kept = gen(fd("src/a/mod.py", M, add=["x = 2"], rem=["x = 1"]))
    assert kept.confidence is Confidence.LOW and kept.type is CommitType.REFACTOR
    grown = gen(fd("src/a/mod.py", M, add=["x = 2"]))
    assert grown.confidence is Confidence.LOW and grown.type is CommitType.FEAT


def test_source_wins_over_tests_and_docs_in_mixed_commit() -> None:
    m = gen(
        fd("src/a/mod.py", A, add=["x"]),
        fd("tests/test_mod.py", A, add=["t"]),
        fd("README.md", M, add=["d"]),
    )
    assert m.type is CommitType.FEAT


# -- scope --------------------------------------------------------------------
@pytest.mark.parametrize(
    ("paths", "scope"),
    [
        (["src/gitgatekeeper/git/a.py", "src/gitgatekeeper/git/b.py"], "git"),
        (["src/gitgatekeeper/core/a.py", "src/gitgatekeeper/git/b.py"], None),
        (["src/gitgatekeeper/a.py"], None),
        (["README.md"], None),
        (["tests/test_a.py"], None),
        (["docs/guide.md"], None),
        (["web/ui/a.ts"], "web"),
        (["lib/net/a.go", "lib/net/b.go"], "net"),
        ([".github/workflows/ci.yml"], None),
        (["My Dir/a.py"], "my-dir"),
        ([], None),
    ],
)
def test_derive_scope(paths: list[str], scope: str | None) -> None:
    assert derive_scope(paths) == scope


# -- length -------------------------------------------------------------------
def test_many_files_are_summarised() -> None:
    files = [
        fd(f"src/gitgatekeeper/git/module_number_{i}.py", A, add=["x"])
        for i in range(8)
    ]
    m = gen(*files)
    assert len(m.header) <= 72
    assert "more" in m.subject or "files" in m.subject


@pytest.mark.parametrize("limit", [30, 50, 72, 100])
def test_header_never_exceeds_the_limit(limit: int) -> None:
    files = [
        fd(
            f"src/pkg/very/long/directory/name/extraordinarily_long_name_{i}.py",
            A,
            add=["x"],
        )
        for i in range(5)
    ]
    m = gen(*files, max_header_length=limit)
    assert len(m.header) <= limit
    assert validate_message(m.text, max_header_length=limit) == []


def test_single_very_long_name_is_truncated_not_overflowing() -> None:
    m = gen(fd("src/p/" + "a" * 120 + ".py", A, add=["x"]))
    assert len(m.header) <= 72


# -- body ---------------------------------------------------------------------
def test_single_file_has_no_body() -> None:
    assert gen(fd("src/a/x.py", A, add=["x"])).body == ""


def test_body_lists_each_file() -> None:
    m = gen(
        fd("src/a/new.py", A, add=["1", "2"]),
        fd("src/a/mod.py", M, add=["1"], rem=["2", "3"]),
        fd("src/a/gone.py", D, rem=["1"]),
        fd("src/a/b.py", R, old_path="src/a/a.py"),
        fd("assets/logo.png", A, binary=True),
    )
    assert m.body.splitlines() == [
        "- added src/a/new.py (+2/-0)",
        "- modified src/a/mod.py (+1/-2)",
        "- deleted src/a/gone.py (+0/-1)",
        "- renamed src/a/a.py -> src/a/b.py",
        "- added assets/logo.png (binary)",
    ]


def test_body_is_capped() -> None:
    files = [fd(f"src/a/f{i}.py", A, add=["x"]) for i in range(14)]
    lines = gen(*files, max_body_files=10).body.splitlines()
    assert len(lines) == 11 and lines[-1] == "- and 4 more files"


def test_body_can_be_disabled() -> None:
    files = [fd("src/a/x.py", A, add=["x"]), fd("src/a/y.py", A, add=["y"])]
    assert gen(*files, include_body=False).body == ""


# -- properties -----------------------------------------------------------------
def test_secrets_in_diff_lines_never_reach_the_message() -> None:
    m = gen(
        fd(
            "src/a/conf.py",
            M,
            add=['password = "hunter2"', "token = 'abc123'"],
            rem=["x"],
        ),
        fd(".env", A, sensitive=True),
    )
    assert "hunter2" not in m.text and "abc123" not in m.text


def test_sensitive_file_name_is_not_hidden_but_content_is_not_needed() -> None:
    m = gen(fd(".env", A, sensitive=True))
    assert m.header  # still produces a valid message


def test_messages_are_always_valid() -> None:
    cases = [
        [fd("README.md", A, add=["x"])],
        [fd("src/a/x.py", M, add=["x"], rem=["y"])],
        [fd("src/a/x.py", D, rem=["y"]), fd("tests/test_x.py", D, rem=["z"])],
        [fd("a.bin", A, binary=True)],
        [fd("src/a/x.py", R, old_path="src/b/y.py")],
    ]
    for files in cases:
        m = gen(*files)
        assert validate_message(m.text) == [], m.text


def test_subject_only_uses_words_from_the_diff() -> None:
    """The description never invents subject matter."""
    verbs = {
        "add",
        "update",
        "remove",
        "rename",
        "move",
        "and",
        "more",
        "to",
        "tests",
        "files",
        "file",
    }
    file = fd("src/gitgatekeeper/git/status_parser.py", M, add=["def parse_status(x):"])
    m = gen(file)
    known = set(
        re.findall(r"[a-z0-9]+", (file.path + " " + " ".join(file.added_lines)).lower())
    )
    for word in re.findall(r"[a-z0-9]+", m.subject.lower()):
        assert word in known or word in verbs, word


def test_deterministic() -> None:
    files = [fd("src/a/x.py", A, add=["x"]), fd("tests/test_x.py", A, add=["t"])]
    assert gen(*files) == gen(*files)


def test_every_decision_has_a_reason() -> None:
    assert gen(fd("src/a/x.py", M, add=["y"])).reasons


def test_mostly_removed_code_is_a_refactor_even_with_a_new_definition() -> None:
    removed = [f"    $x{i} = {i};" for i in range(116)]
    m = gen(
        fd(
            "app/Livewire/Comandas/GerenciarComanda.php",
            M,
            add=["public function registarPagamento(): void", "{", "}"],
            rem=removed,
        )
    )
    assert m.type is CommitType.REFACTOR
    assert m.subject == "simplify registarPagamento"


def test_small_removals_with_a_new_definition_stay_a_feat() -> None:
    m = gen(
        fd(
            "src/a/mod.py",
            M,
            add=["def fresh():", "    return 1"],
            rem=[f"x{i}" for i in range(5)],
        )
    )
    assert m.type is CommitType.FEAT


def test_placeholder_files_do_not_name_the_commit() -> None:
    m = gen(
        fd("gerar-token.ts", A, add=["export function gerarToken() {}"]),
        fd("public/uploads/.gitkeep", A, add=[]),
    )
    assert ".gitkeep" not in m.subject


def test_placeholder_only_commit_is_a_chore() -> None:
    m = gen(fd("public/uploads/.gitkeep", A, add=[]))
    assert m.type is CommitType.CHORE
    assert ".gitkeep" in m.subject
