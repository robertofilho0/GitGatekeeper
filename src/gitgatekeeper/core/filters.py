"""Cheap, in-process filters for paths that never matter to GitGatekeeper.

These run on every raw file-system event, so they must not touch the disk or
spawn processes. ``.gitignore`` rules are applied later, in batches, by
:func:`gitgatekeeper.git.find_ignored`.
"""

from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import PurePath

IGNORED_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "dist",
        "build",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".cache",
        ".idea",
        ".vscode",
        "htmlcov",
    }
)
IGNORED_DIR_SUFFIXES = (".egg-info",)

TEMP_FILE_PATTERNS = (
    "*.swp",
    "*.swo",
    "*.swx",
    "*~",
    ".#*",
    "#*#",
    "*.tmp",
    "*.temp",
    "*.part",
    "*.crdownload",
    ".goutputstream-*",
    "4913",  # vim's write-permission probe file
    "*.pyc",
    "*.pyo",
    ".DS_Store",
    "Thumbs.db",
)


def is_ignored_dir_name(name: str) -> bool:
    """True for directories that are never worth watching (``.git``, ...)."""
    return name in IGNORED_DIR_NAMES or name.endswith(IGNORED_DIR_SUFFIXES)


def is_temporary_file(name: str) -> bool:
    """True for editor swap/backup files and other transient artifacts."""
    return any(fnmatchcase(name, pattern) for pattern in TEMP_FILE_PATTERNS)


def is_ignored_file(relative: PurePath) -> bool:
    """True if the *file* at ``relative`` (to the repo root) is irrelevant.

    A file is irrelevant when it lives under an ignored directory or is a
    temporary file. The final component is only matched as a file name, so a
    legitimate file called ``build`` or ``dist`` is still reported.
    """
    parts = relative.parts
    if not parts:
        return True
    if any(is_ignored_dir_name(part) for part in parts[:-1]):
        return True
    return is_temporary_file(parts[-1])
