"""Deterministic, explainable commit message generator.

The commit *type* is inferred from evidence in the diff and every decision is
recorded in ``CommitMessage.reasons`` together with a confidence level. The
*description* never asserts more than the diff shows: it names files and
identifiers that appear in it, and uses a neutral verb (add/update/remove).
Breaking changes (``!``) are never inferred.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

from gitpilot.git.diff import DiffSummary, FileDiff
from gitpilot.git.models import ChangeType
from gitpilot.intelligence.analysis import (
    FIX_PATTERN,
    PERF_PATTERN,
    FileCategory,
    categorize,
    extract_definitions,
    has_signal,
    is_formatting_only,
)
from gitpilot.intelligence.message import (
    MAX_HEADER_LENGTH,
    CommitMessage,
    CommitType,
    Confidence,
)

_CATEGORY_TYPES = {
    FileCategory.DOCS: CommitType.DOCS,
    FileCategory.TEST: CommitType.TEST,
    FileCategory.CI: CommitType.CI,
    FileCategory.BUILD: CommitType.BUILD,
    FileCategory.CONFIG: CommitType.CHORE,
}
# Tie-break order when non-source categories weigh the same.
_CATEGORY_PRIORITY = (
    FileCategory.BUILD,
    FileCategory.CI,
    FileCategory.TEST,
    FileCategory.DOCS,
    FileCategory.CONFIG,
)
_GENERIC_DIRS = frozenset({"src", "lib", "app", "tests", "test", "docs", "doc"})
_NEW = (ChangeType.ADDED, ChangeType.COPIED)


@dataclass(frozen=True, slots=True)
class _Decision:
    type: CommitType
    confidence: Confidence
    verb: str
    targets: list[str]
    reasons: list[str]
    suffix: str = ""


def _humanize(path: str, *, strip_test: bool = False) -> str:
    stem = PurePosixPath(path).stem or path
    if strip_test:
        stem = stem.removeprefix("test_").removesuffix("_test") or stem
    return stem.replace("_", " ").replace("-", " ")


def derive_scope(paths: list[str]) -> str | None:
    """Scope = first meaningful directory shared by every path, if any."""
    directories = [PurePosixPath(p).parent.parts for p in paths]
    if not directories:
        return None
    common: list[str] = []
    for level in zip(*directories, strict=False):
        if len(set(level)) != 1:
            break
        common.append(level[0])
    if common and common[0].startswith("."):
        return None  # .github/, .circleci/ ...: tooling folders make poor scopes
    if common and common[0] == "src":
        common = common[2:]  # src/<package>/...
    meaningful = [
        part
        for part in common
        if part.lower() not in _GENERIC_DIRS and not part.startswith(".")
    ]
    if not meaningful:
        return None
    scope = "".join(c if c.isalnum() or c in "._-" else "-" for c in meaningful[0])
    return scope.lower().strip("-._") or None


def _verb_for(files: list[FileDiff]) -> str:
    statuses = {f.status for f in files}
    if statuses <= set(_NEW):
        return "add"
    if statuses == {ChangeType.DELETED}:
        return "remove"
    if statuses == {ChangeType.RENAMED}:
        return "rename"
    return "update"


def _dedupe(names: list[str]) -> list[str]:
    return list(dict.fromkeys(names))


class RuleBasedGenerator:
    """Builds Conventional Commit messages from a staged :class:`DiffSummary`."""

    def __init__(
        self,
        *,
        max_header_length: int = MAX_HEADER_LENGTH,
        include_body: bool = True,
        max_body_files: int = 10,
    ) -> None:
        self._max_header = max_header_length
        self._include_body = include_body
        self._max_body_files = max_body_files

    def generate(self, summary: DiffSummary) -> CommitMessage:
        if not summary.files:
            raise ValueError("cannot describe an empty diff")

        categories = {f.path: categorize(f.path) for f in summary.files}
        source = [f for f in summary.files if categories[f.path] is FileCategory.SOURCE]
        if source:
            decision = self._decide_source(source)
            primary = source
        else:
            decision, primary = self._decide_other(summary.files, categories)

        scope = derive_scope([f.path for f in primary])
        subject = self._subject(decision, scope)
        return CommitMessage(
            type=decision.type,
            subject=subject,
            scope=scope,
            body=self._body(summary.files) if self._include_body else "",
            confidence=decision.confidence,
            reasons=tuple(decision.reasons),
        )

    # -- type decision -----------------------------------------------------
    def _decide_source(self, files: list[FileDiff]) -> _Decision:
        stems = _dedupe([_humanize(f.path) for f in files])
        new_files = [f for f in files if f.status in _NEW]
        modified = [f for f in files if f.status not in (*_NEW, ChangeType.DELETED)]
        readable = all(f.content_read or f.binary for f in modified)

        if all(
            f.status is ChangeType.RENAMED and not (f.added or f.removed) for f in files
        ):
            moved = all(
                PurePosixPath(f.old_path or f.path).name == PurePosixPath(f.path).name
                for f in files
            )
            return _Decision(
                CommitType.REFACTOR,
                Confidence.HIGH,
                "move" if moved else "rename",
                _dedupe([self._rename_target(f, moved) for f in files]),
                ["source files were only renamed or moved"],
            )
        if all(f.status is ChangeType.DELETED for f in files):
            return _Decision(
                CommitType.REFACTOR,
                Confidence.MEDIUM,
                "remove",
                stems,
                ["source files were deleted"],
            )
        if new_files:
            return _Decision(
                CommitType.FEAT,
                Confidence.HIGH,
                "add",
                _dedupe([_humanize(f.path) for f in new_files]),
                ["new source files were added"],
            )

        reasons: list[str] = []
        if not readable:
            reasons.append("diff content was not available for every file")
        else:
            if all(
                is_formatting_only(f.added_lines, f.removed_lines) for f in modified
            ):
                return _Decision(
                    CommitType.STYLE,
                    Confidence.HIGH,
                    "update",
                    stems,
                    ["only whitespace changed"],
                )
            added = [line for f in modified for line in f.added_lines]
            if has_signal(added, FIX_PATTERN):
                return _Decision(
                    CommitType.FIX,
                    Confidence.MEDIUM,
                    "update",
                    stems,
                    ["added lines mention a fix (bug, crash, regression, ...)"],
                )
            if has_signal(added, PERF_PATTERN):
                return _Decision(
                    CommitType.PERF,
                    Confidence.MEDIUM,
                    "update",
                    stems,
                    ["added lines mention performance work"],
                )
            names = self._new_public_definitions(modified)
            if names:
                return _Decision(
                    CommitType.FEAT,
                    Confidence.MEDIUM,
                    "add",
                    names,
                    ["new public definitions were added to existing files"],
                )
            reasons.append("no structural or keyword evidence in the diff")

        removed = any(f.removed for f in modified)
        reasons.append("fell back to the shape of the change")
        return _Decision(
            CommitType.REFACTOR if removed else CommitType.FEAT,
            Confidence.LOW,
            "update",
            stems,
            reasons,
        )

    @staticmethod
    def _new_public_definitions(files: list[FileDiff]) -> list[str]:
        names: list[str] = []
        for f in files:
            removed = {d.name for d in extract_definitions(f.removed_lines)}
            names += [
                d.name
                for d in extract_definitions(f.added_lines)
                if d.is_public and d.name not in removed
            ]
        return _dedupe(names)

    @staticmethod
    def _rename_target(f: FileDiff, moved: bool) -> str:
        new = PurePosixPath(f.path).name
        if moved:
            return new
        return f"{PurePosixPath(f.old_path or f.path).name} to {new}"

    def _decide_other(
        self, files: tuple[FileDiff, ...], categories: dict[str, FileCategory]
    ) -> tuple[_Decision, list[FileDiff]]:
        weight: dict[FileCategory, int] = {}
        for f in files:
            weight[categories[f.path]] = weight.get(categories[f.path], 0) + max(
                1, (f.added or 0) + (f.removed or 0)
            )
        winner = max(
            weight,
            key=lambda c: (weight[c], -_CATEGORY_PRIORITY.index(c)),
        )
        group = [f for f in files if categories[f.path] is winner]
        if winner is FileCategory.TEST:
            targets = _dedupe([_humanize(f.path, strip_test=True) for f in group])
            suffix = " tests"
        else:
            targets = _dedupe([PurePosixPath(f.path).name for f in group])
            suffix = ""
        single = len(weight) == 1
        reasons = [f"all changed files are {winner.value} files"]
        if not single:
            reasons = [f"mixed non-source changes; {winner.value} files weigh most"]
        return (
            _Decision(
                _CATEGORY_TYPES[winner],
                Confidence.HIGH if single else Confidence.MEDIUM,
                _verb_for(group),
                targets,
                reasons,
                suffix,
            ),
            group,
        )

    # -- text ---------------------------------------------------------------
    def _subject(self, decision: _Decision, scope: str | None) -> str:
        prefix_length = len(decision.type.value) + (len(scope) + 2 if scope else 0) + 2
        budget = self._max_header - prefix_length
        targets = decision.targets
        total = len(targets)

        for shown in (min(total, 3), 2, 1):
            names = targets[:shown]
            rest = total - len(names)
            phrase = (
                names[0]
                if len(names) == 1
                else f"{', '.join(names[:-1])} and {names[-1]}"
            )
            if rest > 0:
                phrase = (
                    f"{phrase} and {rest} more"
                    if len(names) == 1
                    else f"{', '.join(names)} and {rest} more"
                )
            candidate = f"{decision.verb} {phrase}{decision.suffix}"
            if len(candidate) <= budget:
                return candidate

        counted = f"{decision.verb} {total} file{'s' if total != 1 else ''}"
        if len(counted) <= budget:
            return counted
        return counted[:budget].rstrip()

    def _body(self, files: tuple[FileDiff, ...]) -> str:
        if len(files) < 2:
            return ""
        lines = [f"- {self._describe(f)}" for f in files[: self._max_body_files]]
        hidden = len(files) - self._max_body_files
        if hidden > 0:
            lines.append(f"- and {hidden} more files")
        return "\n".join(lines)

    @staticmethod
    def _describe(f: FileDiff) -> str:
        if f.status is ChangeType.RENAMED and f.old_path:
            return f"renamed {f.old_path} -> {f.path}"
        word = {
            ChangeType.ADDED: "added",
            ChangeType.COPIED: "added",
            ChangeType.DELETED: "deleted",
        }.get(f.status, "modified")
        if f.binary:
            return f"{word} {f.path} (binary)"
        stats = f"+{f.added or 0}/-{f.removed or 0}"
        return f"{word} {f.path} ({stats})"
