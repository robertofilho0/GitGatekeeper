"""Deterministic, explainable commit message generator.

The commit *type* is inferred from evidence in the diff and every decision is
recorded in ``CommitMessage.reasons`` together with a confidence level. The
*description* never asserts more than the diff shows: it names files and
identifiers that appear in it, and uses a neutral verb (add/update/remove).
Breaking changes (``!``) are never inferred.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from gitgatekeeper.git.diff import DiffSummary, FileDiff
from gitgatekeeper.git.models import ChangeType
from gitgatekeeper.intelligence.analysis import (
    FIX_PATTERN,
    PERF_PATTERN,
    FileCategory,
    categorize,
    extract_css_names,
    extract_definitions,
    extract_headings,
    has_signal,
    is_comment_only,
    is_formatting_only,
    is_stylesheet,
)
from gitgatekeeper.intelligence.message import (
    MAX_HEADER_LENGTH,
    CommitMessage,
    CommitType,
    Confidence,
)
from gitgatekeeper.intelligence.profile import ProjectProfile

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
_DOMINANT_SHARE = 0.6  # a module must own this share of the change to be the scope
_MAX_DETAIL_NAMES = 5
_MAX_BODY_LINE = 100
_MARKDOWN = (".md", ".rst", ".adoc")


@dataclass(frozen=True, slots=True)
class _Decision:
    type: CommitType
    confidence: Confidence
    verb: str
    targets: list[str]
    reasons: list[str]
    suffix: str = ""


_MIGRATION_DIRS = frozenset({"migrations", "migrate"})
_MIGRATION_SUFFIXES = frozenset({".php", ".py", ".rb", ".sql", ".js", ".ts", ".cs"})
_PLURAL_SUFFIXES = {" sections": " section", " migrations": " migration"}


def _is_migration(path: str) -> bool:
    pure = PurePosixPath(path)
    return pure.suffix.lower() in _MIGRATION_SUFFIXES and any(
        part.lower() in _MIGRATION_DIRS for part in pure.parent.parts
    )


def _migration_name(path: str) -> str:
    """``2026_01_01_000000_create_orders_table.php`` -> ``orders table``."""
    stem = PurePosixPath(path).stem
    name = re.sub(r"^[\d_\-]+(?=[A-Za-z])", "", stem) or stem
    name = name.replace("_", " ").replace("-", " ").strip()
    for noise in ("create ", "add "):  # the verb of the message already says it
        if name.startswith(noise) and len(name) > len(noise):
            name = name[len(noise) :]
            break
    return name


def _humanize(path: str, *, strip_test: bool = False) -> str:
    pure = PurePosixPath(path)
    stem = pure.stem or path
    if stem.endswith(".d") and pure.suffix in (".ts", ".mts", ".cts"):
        stem = stem[:-2] or stem  # schema.d.ts is "schema"
    if strip_test:
        stem = stem.removeprefix("test_").removesuffix("_test") or stem
        stem = stem.removesuffix("Test") or stem  # PHP/Java/C#: InvoiceTest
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


def _css_base(name: str) -> str:
    return name.split("__")[0].split("-")[0] or name


def _css_names(lines: tuple[str, ...]) -> list[str]:
    """Selector names for a message: exact when few, grouped by prefix when many."""
    names = extract_css_names(lines)
    if len(names) <= 2:
        return names
    return _dedupe([_css_base(n) for n in names])


def _css_target(f: FileDiff) -> str | None:
    """ "heatmap and stats styles" from the selectors a stylesheet change touches."""
    bases = _css_names(f.added_lines or f.removed_lines)
    if not bases:
        return None
    shown = bases[:2]
    more = len(bases) - len(shown)
    phrase = " and ".join(shown)
    return f"{phrase} and {more} more styles" if more > 0 else f"{phrase} styles"


def _new_definition_names(f: FileDiff) -> list[str]:
    """Public classes/types first, then functions, defined by an added file."""
    definitions = [d for d in extract_definitions(f.added_lines) if d.is_public]
    ordered = [d for d in definitions if d.kind != "function"] + [
        d for d in definitions if d.kind == "function"
    ]
    return _dedupe([d.name for d in ordered])


def _comments_target(files: list[FileDiff]) -> str:
    names = _dedupe([PurePosixPath(f.path).name for f in files])
    shown = " and ".join(names[:2])
    more = len(names) - 2
    return f"comments in {shown}" + (f" and {more} more" if more > 0 else "")


PLACEHOLDERS = frozenset({".gitkeep", ".keep"})


def _file_targets(f: FileDiff) -> list[str]:
    """The most specific names for what changed in one source file."""
    if is_stylesheet(f.path):
        target = _css_target(f)
        if target:
            return [target]
        stem = _humanize(f.path)
        return [stem if stem.endswith(("style", "styles")) else stem + " styles"]
    if f.content_read and f.status in _NEW:
        # A new file is best named by its classes/types. Loose function names
        # ("run", "main") say less than the file name, so they stay in the body.
        names = [
            d.name
            for d in extract_definitions(f.added_lines)
            if d.is_public and d.kind != "function"
        ]
        if names:
            return _dedupe(names)[:3]
    if f.touched:
        return list(f.touched)
    return [_humanize(f.path)]


class RuleBasedGenerator:
    """Builds Conventional Commit messages from a staged :class:`DiffSummary`."""

    def __init__(
        self,
        *,
        max_header_length: int = MAX_HEADER_LENGTH,
        include_body: bool = True,
        max_body_files: int = 10,
        profile: ProjectProfile | None = None,
    ) -> None:
        self._profile = profile
        self._max_header = max_header_length
        self._include_body = include_body
        self._max_body_files = max_body_files

    def generate(self, summary: DiffSummary) -> CommitMessage:
        if not summary.files:
            raise ValueError("cannot describe an empty diff")

        categories = {f.path: categorize(f.path) for f in summary.files}
        source = [f for f in summary.files if categories[f.path] is FileCategory.SOURCE]
        # Placeholders (.gitkeep) say nothing about the change; name the rest.
        meaningful = [
            f for f in source if f.path.rsplit("/", 1)[-1] not in PLACEHOLDERS
        ]
        placeholder_only = bool(source) and not meaningful
        source = meaningful or source
        if placeholder_only:
            added = all(f.status in _NEW for f in source)
            decision = _Decision(
                CommitType.CHORE,
                Confidence.HIGH,
                "add" if added else "update",
                _dedupe([PurePosixPath(f.path).name for f in source]),
                ["only placeholder files changed"],
            )
            primary = source
        elif source:
            decision = self._decide_source(source)
            if all(_is_migration(f.path) for f in source):
                names = _dedupe(
                    [
                        _migration_name(f.path)
                        for f in sorted(source, key=lambda f: f.path)
                    ]
                )
                decision = replace(
                    decision,
                    targets=names,
                    suffix=" migrations",  # _subject singularizes it when needed
                )
            primary = source
        else:
            decision, primary = self._decide_other(summary.files, categories)

        scope = self._scope(primary, source_group=bool(source))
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
        # The biggest changes name the commit; sorted() is stable, so equal
        # sizes keep their original (alphabetical) order.
        files = sorted(files, key=lambda f: -((f.added or 0) + (f.removed or 0)))
        stems = _dedupe([_humanize(f.path) for f in files])
        specific = _dedupe([t for f in files for t in _file_targets(f)])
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
                _dedupe([t for f in new_files for t in _file_targets(f)]),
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
            if all(
                is_comment_only(f.path, f.added_lines, f.removed_lines)
                for f in modified
            ):
                return _Decision(
                    CommitType.DOCS,
                    Confidence.MEDIUM,
                    "update",
                    [_comments_target(modified)],
                    ["only comments changed"],
                )
            added = [line for f in modified for line in f.added_lines]
            if has_signal(added, FIX_PATTERN):
                return _Decision(
                    CommitType.FIX,
                    Confidence.MEDIUM,
                    "update",
                    specific,
                    ["added lines mention a fix (bug, crash, regression, ...)"],
                )
            if has_signal(added, PERF_PATTERN):
                return _Decision(
                    CommitType.PERF,
                    Confidence.MEDIUM,
                    "update",
                    specific,
                    ["added lines mention performance work"],
                )
            added_total = sum(f.added or 0 for f in modified)
            removed_total = sum(f.removed or 0 for f in modified)
            names = self._new_public_definitions(modified)
            if removed_total >= 30 and removed_total >= 3 * added_total:
                return _Decision(
                    CommitType.REFACTOR,
                    Confidence.MEDIUM,
                    "simplify",
                    names or specific,
                    ["the change mostly removes code"],
                )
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
            specific,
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
        verb = _verb_for(group)
        if winner is FileCategory.TEST:
            targets = _dedupe([_humanize(f.path, strip_test=True) for f in group])
            suffix = " tests"
        elif winner is FileCategory.DOCS and (
            headings := _dedupe([h for f in group for h in self._headings(f)])
        ):
            targets, verb = headings, "document"
            suffix = " sections"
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
                verb,
                targets,
                reasons,
                suffix,
            ),
            group,
        )

    @staticmethod
    def _headings(f: FileDiff) -> list[str]:
        if not f.content_read or f.status is not ChangeType.MODIFIED:
            return []
        if not f.path.lower().endswith(_MARKDOWN):
            return []
        return extract_headings(f.added_lines)

    # -- scope --------------------------------------------------------------
    def _scope(self, primary: list[FileDiff], *, source_group: bool) -> str | None:
        paths = [f.path for f in primary]
        if self._profile is not None and source_group:
            weight: dict[str, int] = {}
            for f in primary:
                module = self._profile.module_for(f.path)
                if module:
                    weight[module] = weight.get(module, 0) + max(
                        1, (f.added or 0) + (f.removed or 0)
                    )
            total = sum(max(1, (f.added or 0) + (f.removed or 0)) for f in primary)
            if weight:
                module, share = max(weight.items(), key=lambda kv: (kv[1], kv[0]))
                if share / total >= _DOMINANT_SHARE:
                    return module
        return derive_scope(paths)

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
            suffix = decision.suffix
            if suffix in _PLURAL_SUFFIXES:
                # "A", "A and 1 more section", "A, B and 1 more section"
                if rest == 1 or (rest == 0 and len(names) == 1):
                    suffix = _PLURAL_SUFFIXES[suffix]
            candidate = f"{decision.verb} {phrase}{suffix}"
            if len(candidate) <= budget:
                return candidate

        counted = f"{decision.verb} {total} file{'s' if total != 1 else ''}"
        if len(counted) <= budget:
            return counted
        return counted[:budget].rstrip()

    def _body(self, files: tuple[FileDiff, ...]) -> str:
        if len(files) < 2:
            only = files[0] if files else None
            names = self._detail_names(only) if only else []
            if len(names) <= 3:
                return ""
        lines = [f"- {self._describe(f)}" for f in files[: self._max_body_files]]
        hidden = len(files) - self._max_body_files
        if hidden > 0:
            lines.append(f"- and {hidden} more files")
        return "\n".join(lines)

    def _detail_names(self, f: FileDiff) -> list[str]:
        """Identifiers (or headings, or selectors) that explain a file's change."""
        if f.binary or f.sensitive or not f.content_read:
            return []
        if f.status is ChangeType.DELETED:
            return [d.name for d in extract_definitions(f.removed_lines)]
        if is_stylesheet(f.path):
            return _css_names(f.added_lines)
        if f.path.lower().endswith(_MARKDOWN):
            return self._headings(f)
        if categorize(f.path) is not FileCategory.SOURCE:
            return []
        if f.status in _NEW:
            return _new_definition_names(f)
        return list(f.touched)

    def _describe(self, f: FileDiff) -> str:
        if f.status is ChangeType.RENAMED and f.old_path:
            return f"renamed {f.old_path} -> {f.path}"
        word = {
            ChangeType.ADDED: "added",
            ChangeType.COPIED: "added",
            ChangeType.DELETED: "deleted",
        }.get(f.status, "modified")
        if f.binary:
            return f"{word} {f.path} (binary)"
        line = f"{word} {f.path} (+{f.added or 0}/-{f.removed or 0})"
        names = self._detail_names(f)
        if names:
            shown = ", ".join(names[:_MAX_DETAIL_NAMES])
            more = len(names) - _MAX_DETAIL_NAMES
            line += f": {shown}" + (f" and {more} more" if more > 0 else "")
        if len(line) > _MAX_BODY_LINE:
            line = line[: _MAX_BODY_LINE - 3].rstrip() + "..."
        return line
