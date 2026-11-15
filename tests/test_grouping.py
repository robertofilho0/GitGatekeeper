"""Splitting changes into groups (pure function)."""

from __future__ import annotations

import pytest

from gitpilot.core.grouping import MAX_GROUPS, group_paths, kind_of


def module_of(path: str) -> str | None:
    parts = path.split("/")
    return parts[1] if len(parts) > 2 and parts[0] in {"src", "tests"} else None


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("README.md", "docs"),
        ("docs/guide.rst", "docs"),
        ("notes.txt", "code"),
        ("docs/notes.txt", "docs"),
        ("pyproject.toml", "config"),
        (".github/workflows/ci.yml", "config"),
        ("requirements-dev.txt", "config"),
        ("config/app.yaml", "config"),
        ("src/app.py", "code"),
        ("tests/test_app.py", "code"),
    ],
)
def test_kind_of(path: str, kind: str) -> None:
    assert kind_of(path) == kind


def test_module_code_and_its_tests_stay_together() -> None:
    groups = group_paths(
        ["src/billing/a.py", "tests/billing/test_a.py", "src/users/b.py"], module_of
    )
    assert groups == [
        ("src/billing/a.py", "tests/billing/test_a.py"),
        ("src/users/b.py",),
    ]


def test_docs_and_config_get_their_own_groups_last() -> None:
    groups = group_paths(
        ["pyproject.toml", "README.md", "src/billing/a.py", "src/users/b.py"],
        module_of,
    )
    assert groups[-2:] == [("README.md",), ("pyproject.toml",)]
    assert len(groups) == 4


def test_single_group_is_not_split() -> None:
    assert group_paths(["src/billing/a.py", "src/billing/b.py"], module_of) == [
        ("src/billing/a.py", "src/billing/b.py")
    ]


def test_too_many_groups_fall_back_to_one_commit() -> None:
    paths = [f"src/m{i}/x.py" for i in range(MAX_GROUPS + 1)]
    assert group_paths(paths, module_of) == [tuple(sorted(paths))]


def test_is_an_exact_partition_and_deterministic() -> None:
    paths = ["b.md", "src/x/a.py", "src/y/a.py", "setup.cfg", "src/x/b.py"]
    first = group_paths(paths, module_of)
    assert sorted(p for g in first for p in g) == sorted(paths)
    assert group_paths(list(reversed(paths)), module_of) == first


def test_empty() -> None:
    assert group_paths([], module_of) == []
