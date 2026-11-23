"""Batch ``.gitignore`` evaluation through ``git check-ignore``.

Delegating to Git keeps the semantics exact (nested ``.gitignore`` files,
negation, ``.git/info/exclude`` and the user's global excludes) without adding
a dependency, and one call can answer for many paths.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from gitgatekeeper.git.repository import GitError, run_git


def find_ignored(repo: Path, paths: Iterable[str]) -> set[str]:
    """Return the subset of ``paths`` (relative to ``repo``) that Git ignores.

    Files already tracked by Git are never reported as ignored. Raises
    :class:`GitError` if Git cannot answer (for example, ``repo`` is not a
    repository any more).
    """
    unique = list(dict.fromkeys(paths))
    if not unique:
        return set()

    payload = "\0".join(unique) + "\0"
    result = run_git(["check-ignore", "-z", "--stdin"], cwd=repo, input_text=payload)
    if result.returncode == 0:
        return {item for item in result.stdout.split("\0") if item}
    if result.returncode == 1:  # none of the paths is ignored
        return set()
    raise GitError(
        f"git check-ignore failed in {repo} "
        f"(exit {result.returncode}): {result.stderr.strip()}"
    )
