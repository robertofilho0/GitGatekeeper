"""Local code understanding: definitions touched, selectors, headings."""

from __future__ import annotations

import pytest

from gitgatekeeper.git.diff import (
    parse_added_line_numbers,
    read_staged_diff,
    read_staged_text,
)
from gitgatekeeper.intelligence.analysis import (
    enclosing_definitions,
    extract_css_names,
    extract_definitions,
    extract_headings,
    is_stylesheet,
)
from gitgatekeeper.intelligence.context import add_touched_definitions

from .conftest import RepoFactory
from .diff_helpers import commit_all, git, write

PY = """\
import os


class Cart:
    def total(self):
        return 1

    def add(self, item):
        self.items.append(item)


def helper():
    return 2
"""

PHP = """\
<?php

final class ShiftService
{
    public function add(string $name): void
    {
        $x = 1;
    }

    private static function sort(array $s): array
    {
        return $s;
    }
}
"""


def names(source: str, *lines: int) -> list[str]:
    return enclosing_definitions(source.split("\n"), lines)


def test_method_inside_class_is_qualified() -> None:
    assert names(PY, 6) == ["Cart.total"]
    assert names(PY, 9) == ["Cart.add"]


def test_module_level_function_and_top_level_code() -> None:
    assert names(PY, 13) == ["helper"]
    assert names(PY, 1) == []


def test_a_definition_line_counts_as_that_definition() -> None:
    assert names(PY, 5) == ["Cart.total"]
    assert names(PY, 4) == ["Cart"]


def test_line_between_methods_belongs_to_the_class() -> None:
    assert names(PY.replace("\n\n    def add", "\n    X = 1\n    def add"), 7) == [
        "Cart"
    ]


def test_several_changes_dedupe_and_keep_order() -> None:
    assert names(PY, 9, 6, 9, 13) == ["Cart.add", "Cart.total", "helper"]


def test_blank_and_out_of_range_lines_are_ignored() -> None:
    assert names(PY, 3, 0, 999, -1) == []


def test_php_methods_with_modifiers() -> None:
    assert names(PHP, 7) == ["ShiftService.add"]
    assert names(PHP, 12) == ["ShiftService.sort"]
    assert names(PHP, 3) == ["ShiftService"]


def test_tabs_count_as_indentation() -> None:
    src = "class A:\n\tdef f(self):\n\t\treturn 1\n"
    assert names(src, 3) == ["A.f"]


def test_php_definitions_are_extracted() -> None:
    found = {d.name: d.kind for d in extract_definitions(PHP.split("\n"))}
    assert found == {"ShiftService": "class", "add": "function", "sort": "function"}


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([".heatmap-cell {", "  width: 12px;", "}"], ["heatmap-cell"]),
        ([".a, .b:hover {"], ["a", "b"]),
        ([".stats dt { color: red; }"], ["stats"]),
        (["/* .old { */", "// .also {"], []),
        (["@media (min-width: 640px) {"], []),
        (["  color: #fff;", "  margin: 1.5px;"], []),
        (["a.btn.primary {"], ["btn", "primary"]),
    ],
)
def test_css_selectors(lines: list[str], expected: list[str]) -> None:
    assert extract_css_names(lines) == expected


def test_is_stylesheet() -> None:
    assert is_stylesheet("a/b/STYLE.CSS") and is_stylesheet("x.scss")
    assert not is_stylesheet("style.py")


def test_headings_skip_titles_code_fences_and_markup() -> None:
    lines = [
        "# Title",
        "## Testes",
        "```bash",
        "## not a heading",
        "```",
        "### Calendário de `constância`",
        "####### too deep",
        "text",
    ]
    assert extract_headings(lines) == ["Testes", "Calendário de constância"]
    assert extract_headings(lines, min_level=1)[0] == "Title"


def test_heading_text_is_bounded() -> None:
    [heading] = extract_headings(["## " + "x" * 200])
    assert len(heading) <= 50


def test_added_line_numbers_follow_the_new_file() -> None:
    patch = (
        "diff --git a/f b/f\n--- a/f\n+++ b/f\n"
        "@@ -2,0 +3,2 @@\n+a\n+b\n"
        "@@ -10 +12 @@\n-old\n+new\n"
    )
    assert parse_added_line_numbers(patch) == [3, 4, 12]
    assert parse_added_line_numbers(patch, limit=2) == [3, 4]
    assert parse_added_line_numbers("") == []


# -- against a real repository -----------------------------------------------


def staged_touched(repo, path: str) -> tuple[str, ...]:
    git(repo, "add", "-A")
    summary = add_touched_definitions(read_staged_diff(repo), repo)
    return next(f.touched for f in summary.files if f.path == path)


def test_real_repo_modified_method_is_found(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "cart.py", PY)
    commit_all(repo)
    write(repo, "cart.py", PY.replace("return 1", "return 42"))
    assert staged_touched(repo, "cart.py") == ("Cart.total",)


def test_real_repo_multiple_changes(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "cart.py", PY)
    commit_all(repo)
    changed = PY.replace("return 1", "return 42").replace("return 2", "return 3")
    write(repo, "cart.py", changed)
    assert staged_touched(repo, "cart.py") == ("Cart.total", "helper")


def test_real_repo_php_file(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "src/ShiftService.php", PHP)
    commit_all(repo)
    write(repo, "src/ShiftService.php", PHP.replace("$x = 1;", "$x = 2;"))
    assert staged_touched(repo, "src/ShiftService.php") == ("ShiftService.add",)


def test_context_skips_sensitive_binary_deleted_and_styles(
    make_repo: RepoFactory,
) -> None:
    repo = make_repo("r")
    write(repo, ".env", "A=1\n")
    write(repo, "gone.py", "def gone():\n    return 1\n")
    write(repo, "x.css", ".a { color: red; }\n")
    commit_all(repo)
    write(repo, ".env", "A=2\n")
    (repo / "gone.py").unlink()
    write(repo, "x.css", ".a { color: blue; }\n")
    (repo / "blob.bin").write_bytes(b"\0\1\2")
    git(repo, "add", "-A")
    summary = add_touched_definitions(read_staged_diff(repo), repo)
    assert all(f.touched == () for f in summary.files)


def test_context_never_breaks_when_the_blob_is_unreadable(
    make_repo: RepoFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo("r")
    write(repo, "a.py", "def a():\n    return 1\n")
    commit_all(repo)
    write(repo, "a.py", "def a():\n    return 2\n")
    git(repo, "add", "-A")
    summary = read_staged_diff(repo)

    def boom(*args: object) -> list[str]:
        raise OSError("nope")

    monkeypatch.setattr("gitgatekeeper.intelligence.context.read_staged_text", boom)
    assert add_touched_definitions(summary, repo).files[0].touched == ()


def test_read_staged_text_handles_odd_names(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "my file [1].py", "x = 1\n")
    git(repo, "add", "-A")
    assert read_staged_text(repo, "my file [1].py") == ["x = 1", ""]
    assert read_staged_text(repo, "missing.py") is None


def test_context_does_not_touch_the_repository(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "a.py", "def a():\n    return 1\n")
    commit_all(repo)
    write(repo, "a.py", "def a():\n    return 2\n")
    git(repo, "add", "-A")
    before = git(repo, "status", "--porcelain=v2").stdout
    summary = read_staged_diff(repo)
    add_touched_definitions(summary, repo)
    assert git(repo, "status", "--porcelain=v2").stdout == before
    assert not (repo / ".git" / "index.lock").exists()


def test_huge_staged_files_are_not_read(
    make_repo: RepoFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo("r")
    write(repo, "big.py", "def f():\n    return 1\n" * 10)
    git(repo, "add", "-A")
    monkeypatch.setattr("gitgatekeeper.git.diff.MAX_BLOB_BYTES", 50)
    assert read_staged_text(repo, "big.py") is None
    summary = add_touched_definitions(read_staged_diff(repo), repo)
    assert summary.files[0].touched == ()
