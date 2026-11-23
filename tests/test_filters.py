from __future__ import annotations

from pathlib import PurePath

import pytest

from gitgatekeeper.core.events import (
    ChangeKind,
    FileChange,
    drop_ignored,
    translate_file_event,
)
from gitgatekeeper.core.filters import is_ignored_dir_name, is_ignored_file


@pytest.mark.parametrize(
    "path",
    [
        ".git/index",
        ".venv/lib/x.py",
        "node_modules/a/b.js",
        "src/__pycache__/m.cpython-312.pyc",
        "dist/pkg.whl",
        "build/out.o",
        ".pytest_cache/v/x",
        "src/gitgatekeeper.egg-info/PKG-INFO",
        "pkg/node_modules/x.js",
        ".a.py.swp",
        "a.py~",
        ".#a.py",
        "#a.py#",
        "download.crdownload",
        "4913",
        "mod.pyc",
        ".DS_Store",
    ],
)
def test_irrelevant_files(path: str) -> None:
    assert is_ignored_file(PurePath(path))


@pytest.mark.parametrize(
    "path", ["src/app.py", "README.md", "build", "dist", "docs/build.md", ".env"]
)
def test_relevant_files(path: str) -> None:
    # A *file* named like an ignored directory is still relevant, and so is
    # .env: the commit engine (not the monitor) decides what to do with it.
    assert not is_ignored_file(PurePath(path))


def test_ignored_dir_names() -> None:
    assert is_ignored_dir_name(".git")
    assert is_ignored_dir_name("foo.egg-info")
    assert not is_ignored_dir_name("src")


def test_plain_events_are_filtered() -> None:
    assert translate_file_event(ChangeKind.MODIFIED, PurePath("a.swp")) is None  # type: ignore[arg-type]


def test_atomic_save_becomes_modification() -> None:
    change = translate_file_event(
        ChangeKind.MOVED,
        PurePath("a.py.tmp"),
        PurePath("a.py"),  # type: ignore[arg-type]
    )
    assert change == FileChange(ChangeKind.MODIFIED, PurePath("a.py"))  # type: ignore[arg-type]


def test_rename_to_temp_name_is_deletion() -> None:
    change = translate_file_event(
        ChangeKind.MOVED,
        PurePath("a.py"),
        PurePath("a.py~"),  # type: ignore[arg-type]
    )
    assert change is not None and change.kind is ChangeKind.DELETED


def test_move_between_ignored_paths_is_dropped() -> None:
    assert (
        translate_file_event(
            ChangeKind.MOVED,
            PurePath("a.swp"),
            PurePath("b.swp"),  # type: ignore[arg-type]
        )
        is None
    )


def test_move_requires_destination() -> None:
    with pytest.raises(ValueError):
        translate_file_event(ChangeKind.MOVED, PurePath("a"))  # type: ignore[arg-type]


def test_drop_ignored_rules() -> None:
    from pathlib import Path

    changes = (
        FileChange(ChangeKind.MODIFIED, Path("keep.py")),
        FileChange(ChangeKind.MODIFIED, Path("out.log")),
        FileChange(ChangeKind.MOVED, Path("out.log"), Path("real.py")),
        FileChange(ChangeKind.MOVED, Path("real2.py"), Path("out2.log")),
        FileChange(ChangeKind.MOVED, Path("a.log"), Path("b.log")),
        FileChange(ChangeKind.MOVED, Path("x.py"), Path("y.py")),
    )
    ignored = {"out.log", "out2.log", "a.log", "b.log"}
    result = drop_ignored(changes, ignored)
    assert result == (
        FileChange(ChangeKind.MODIFIED, Path("keep.py")),
        FileChange(ChangeKind.MODIFIED, Path("real.py")),
        FileChange(ChangeKind.DELETED, Path("real2.py")),
        FileChange(ChangeKind.MOVED, Path("x.py"), Path("y.py")),
    )
