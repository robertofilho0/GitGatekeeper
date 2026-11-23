"""Local enrichment of a staged diff: which definitions did the change touch?

For each source file the staged version is read with ``git cat-file`` and every
added line is mapped to the function or class that contains it. Only
identifiers are kept. Nothing leaves the machine and no program from the
repository is executed.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from gitgatekeeper.git.diff import DiffSummary, FileDiff, read_staged_text
from gitgatekeeper.git.models import ChangeType
from gitgatekeeper.intelligence.analysis import (
    FileCategory,
    categorize,
    enclosing_definitions,
    is_stylesheet,
)

logger = logging.getLogger(__name__)


def _wants_context(f: FileDiff) -> bool:
    return (
        f.content_read
        and not f.binary
        and not f.sensitive
        and f.status is not ChangeType.DELETED
        and bool(f.added_line_numbers)
        and categorize(f.path) is FileCategory.SOURCE
        and not is_stylesheet(f.path)
    )


def add_touched_definitions(summary: DiffSummary, repo: Path) -> DiffSummary:
    """Return ``summary`` with ``FileDiff.touched`` filled in where possible.

    Best effort: any problem leaves a file without extra context and never
    blocks a commit.
    """
    files: list[FileDiff] = []
    for f in summary.files:
        if _wants_context(f):
            try:
                text = read_staged_text(repo, f.path)
            except Exception:  # context is optional; never block a commit
                logger.warning("could not read staged text of %s", f.path)
                text = None
            if text is not None:
                names = enclosing_definitions(text, f.added_line_numbers)
                f = replace(f, touched=tuple(names))
        files.append(f)
    return DiffSummary(tuple(files))
