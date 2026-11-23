"""Commit Engine: turns a repository's pending changes into one safe commit.

Safety model, in order of importance:

* **Never touch what the user prepared.** Anything already in the index is the
  user's. The engine only selects files that are *not* staged at all; a file the
  user staged, even partly, is left alone. The commit uses ``git commit --only``
  with an explicit path list, so the user's staged changes stay staged and out
  of the commit.
* **Prefer doing nothing.** Operations in progress, conflicts, a detached HEAD, a
  locked index, too many files, a possible secret, content that cannot be
  inspected, or any change of state while working all end in a skipped cycle
  with a reason, never in a guess.
* **Never destroy.** The only undo is ``git reset`` limited to the engine's own
  paths. There is no ``reset --hard``, ``clean``, ``checkout --`` or forced
  operation anywhere, and working-tree files are never rewritten.
* **Verify.** State is re-read after staging and again after committing.

Hooks and signing configured in the repository run as usual: bypassing them
would defeat checks the user chose to have.
"""

from __future__ import annotations

import hashlib
import logging
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from gitgatekeeper.core.locking import LockHeldError, RepositoryLock
from gitgatekeeper.git.analyzer import analyze_repository
from gitgatekeeper.git.diff import DiffSummary, read_staged_diff
from gitgatekeeper.git.models import ChangeType, FileStatus, RepositorySnapshot
from gitgatekeeper.git.repository import GitError, find_repository_root, run_git
from gitgatekeeper.git.secrets import SecretFinding, scan_lines
from gitgatekeeper.git.sensitive import is_lockfile, is_sensitive_path
from gitgatekeeper.intelligence.context import add_touched_definitions
from gitgatekeeper.intelligence.message import CommitMessage
from gitgatekeeper.intelligence.provider import (
    MessageGenerator,
    generate_commit_message,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_FILES = 50
GIT_WRITE_TIMEOUT_SECONDS = 30.0
COMMIT_TIMEOUT_SECONDS = 120.0  # pre-commit hooks can be slow
_STDERR_TAIL = 500
_QUERY_BATCH = 200  # paths per read-only git call


class Outcome(StrEnum):
    COMMITTED = "committed"
    NOTHING_TO_COMMIT = "nothing-to-commit"
    SKIPPED = "skipped"
    DRY_RUN = "dry-run"
    HELD = "held"  # prepared, waiting for the user's approval
    FAILED = "failed"


class Reason(StrEnum):
    NO_CHANGES = "no-changes"
    ONLY_USER_STAGED = "only-user-staged"
    LOCKED = "locked"
    BLOCKED = "blocked"
    TOO_MANY_FILES = "too-many-files"
    POSSIBLE_SECRET = "possible-secret"
    UNVERIFIABLE_CONTENT = "unverifiable-content"
    CONCURRENT_CHANGE = "concurrent-change"
    DUPLICATE = "duplicate"
    GIT_FAILED = "git-failed"
    COMMIT_REJECTED = "commit-rejected"
    PROTECTED_BRANCH = "protected-branch"


@dataclass(frozen=True, slots=True)
class CommitResult:
    outcome: Outcome
    repo: Path
    reason: Reason | None = None
    detail: str = ""
    commit: str | None = None  # full object id of the new commit
    message: CommitMessage | None = None
    files: tuple[str, ...] = ()  # paths the commit contains (or would contain)
    skipped_files: tuple[tuple[str, str], ...] = ()  # (path, why it was left out)
    findings: tuple[SecretFinding, ...] = ()
    warnings: tuple[str, ...] = ()
    fingerprint: str | None = None
    branch: str | None = None
    # Hash of the exact content of ``files`` (without HEAD), for approvals.
    content_digest: str | None = None

    @property
    def committed(self) -> bool:
        return self.outcome is Outcome.COMMITTED


@dataclass(frozen=True, slots=True)
class Selection:
    selected: tuple[FileStatus, ...]
    skipped: tuple[tuple[str, str], ...]


def select_files(snapshot: RepositorySnapshot) -> Selection:
    """Choose the files the engine may commit; everything else is left alone."""
    selected: list[FileStatus] = []
    skipped: list[tuple[str, str]] = []
    for status in snapshot.files:
        reason = _exclusion_reason(status)
        if reason is None:
            selected.append(status)
        else:
            skipped.append((status.path, reason))
    return Selection(tuple(selected), tuple(skipped))


def _exclusion_reason(status: FileStatus) -> str | None:
    if status.conflicted:
        return "conflicted"
    if status.staged is not None:
        return "already staged by the user"
    if status.submodule:
        return "submodule"
    if is_sensitive_path(status.path):
        return "sensitive file name"
    if status.unstaged is ChangeType.ADDED and not status.untracked:
        return "marked with intent-to-add by the user"
    return None


Grouper = Callable[[tuple[str, ...]], list[tuple[str, ...]]]


@dataclass(frozen=True, slots=True)
class _Plan:
    """What one cycle intends to commit (empty before a selection exists)."""

    root: Path
    paths: tuple[str, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()
    branch: str | None = None


@dataclass(frozen=True, slots=True)
class Approval:
    """What the user approved: exactly this content, on this branch, this message."""

    content_digest: str
    branch: str | None
    message: CommitMessage


def _staged_paths(snapshot: RepositorySnapshot) -> set[str]:
    """Paths touched by the index, counting both ends of a staged rename."""
    return {p for f in snapshot.staged for p in (f.path, f.orig_path) if p}


class _Stop(Exception):
    """Internal: end the cycle with a prepared result."""

    def __init__(self, result: CommitResult) -> None:
        super().__init__(result.detail)
        self.result = result


class CommitEngine:
    def __init__(
        self,
        *,
        lock_dir: Path,
        generator: MessageGenerator | None = None,
        generator_for: Callable[[Path], MessageGenerator | None] | None = None,
        max_files: int = DEFAULT_MAX_FILES,
        is_duplicate: Callable[[str], bool] | None = None,
        dry_run: bool = False,
        is_protected: Callable[[Path, str], bool] | None = None,
        grouper_for: Callable[[Path], Grouper | None] | None = None,
        max_files_for: Callable[[Path], int] | None = None,
        secret_allow_for: Callable[[Path], Sequence[str]] | None = None,
        hold_for: Callable[[Path], bool] | None = None,
    ) -> None:
        """
        ``lock_dir`` holds the per-repository lock files. ``is_duplicate`` is
        asked about the change-set fingerprint right before committing; return
        True to refuse a change set that was already committed.
        ``generator_for`` picks a message generator per repository (for example
        one that knows the project's architecture); it wins over ``generator``.
        If it fails, the built-in rules are used.
        ``is_protected(root, branch)`` returning True makes the engine refuse to
        commit on that branch. ``grouper_for(root)`` returns a function that
        splits the changed paths into groups for :meth:`run_all`; ``None``
        means one commit for everything. ``hold_for(root)`` returning True
        makes the engine prepare the commit (every check runs) but stop short of
        committing: the result is ``HELD`` and the user decides later through
        :meth:`approve`.
        """
        if max_files < 1:
            raise ValueError("max_files must be at least 1")
        self._lock_dir = lock_dir
        self._generator = generator
        self._generator_for = generator_for
        self._max_files = max_files
        self._is_duplicate = is_duplicate
        self._dry_run = dry_run
        self._is_protected = is_protected
        self._grouper_for = grouper_for
        self._max_files_for = max_files_for
        self._secret_allow_for = secret_allow_for
        self._hold_for = hold_for

    def _pick_generator(self, root: Path) -> MessageGenerator | None:
        if self._generator_for is None:
            return self._generator
        try:
            return self._generator_for(root)
        except Exception:  # a broken profile must never block a commit
            logger.warning("could not build a generator for %s", root, exc_info=True)
            return None

    def run(self, repo: Path) -> CommitResult:
        """Run one commit cycle for ``repo``. Never raises for Git problems."""
        try:
            root = find_repository_root(repo)
            if root is None:
                return CommitResult(
                    Outcome.FAILED,
                    repo,
                    Reason.GIT_FAILED,
                    f"not a Git repository: {repo}",
                )
            try:
                with RepositoryLock(self._lock_dir, root):
                    return self._cycle(root)
            except LockHeldError as exc:
                return CommitResult(Outcome.SKIPPED, root, Reason.LOCKED, str(exc))
        except (GitError, OSError) as exc:
            logger.error("commit cycle failed for %s: %s", repo, exc)
            return CommitResult(Outcome.FAILED, repo, Reason.GIT_FAILED, str(exc))

    def approve(
        self,
        repo: Path,
        paths: Sequence[str],
        approval: Approval,
    ) -> CommitResult:
        """Commit ``paths`` once, if they are exactly what the user approved.

        Every guard of a normal cycle still applies (protected branch, secret
        scan, conflict markers, locks). In addition the branch and the content
        of the files must be the same as when the commit was proposed; if
        anything differs, nothing is committed.
        """
        try:
            root = find_repository_root(repo)
            if root is None:
                return CommitResult(
                    Outcome.FAILED,
                    repo,
                    Reason.GIT_FAILED,
                    f"not a Git repository: {repo}",
                )
            try:
                with RepositoryLock(self._lock_dir, root):
                    return self._cycle(root, only=frozenset(paths), approval=approval)
            except LockHeldError as exc:
                return CommitResult(Outcome.SKIPPED, root, Reason.LOCKED, str(exc))
        except (GitError, OSError) as exc:
            logger.error("approved commit failed for %s: %s", repo, exc)
            return CommitResult(Outcome.FAILED, repo, Reason.GIT_FAILED, str(exc))

    def run_all(self, repo: Path) -> list[CommitResult]:
        """Like :meth:`run`, but one commit per group of related files.

        Everything happens under a single lock. The loop stops at the first
        group that is not committed; whatever is left is picked up by the next
        cycle, so nothing is lost and nothing is forced.
        """
        try:
            root = find_repository_root(repo)
            if root is None:
                return [self.run(repo)]
            try:
                with RepositoryLock(self._lock_dir, root):
                    return self._cycle_groups(root)
            except LockHeldError as exc:
                return [CommitResult(Outcome.SKIPPED, root, Reason.LOCKED, str(exc))]
        except (GitError, OSError) as exc:
            logger.error("commit cycle failed for %s: %s", repo, exc)
            return [CommitResult(Outcome.FAILED, repo, Reason.GIT_FAILED, str(exc))]

    def _cycle_groups(self, root: Path) -> list[CommitResult]:
        groups = self._plan_groups(root)
        if len(groups) <= 1:
            return [self._cycle(root)]
        results: list[CommitResult] = []
        for group in groups:
            result = self._cycle(root, only=frozenset(group))
            if result.outcome is Outcome.NOTHING_TO_COMMIT and results:
                continue  # that group vanished meanwhile; the rest may go on
            results.append(result)
            # A held group leaves the repository untouched, so the next group
            # can be prepared too; anything else ends the cycle.
            if result.outcome not in (Outcome.COMMITTED, Outcome.HELD):
                break
        return results

    def _plan_groups(self, root: Path) -> list[tuple[str, ...]]:
        if self._grouper_for is None:
            return []
        snapshot = analyze_repository(root)
        if snapshot.blockers or self._protected(root, snapshot):
            return []
        selected = select_files(snapshot).selected
        if not selected or len(selected) > self._limit(root):
            return []  # the plain cycle reports these cases
        try:
            grouper = self._grouper_for(root)
            if grouper is None:
                return []
            groups = grouper(tuple(f.path for f in selected))
        except Exception:  # grouping is a nicety, never a reason to fail
            logger.warning("could not group changes for %s", root, exc_info=True)
            return []
        # Defensive: the groups must be an exact partition of the selection.
        flat = [p for g in groups for p in g]
        if sorted(flat) != sorted(f.path for f in selected):
            logger.warning("ignoring an inconsistent grouping for %s", root)
            return []
        return groups

    def _secret_allow(self, root: Path) -> tuple[str, ...]:
        if self._secret_allow_for is None:
            return ()
        try:
            return tuple(self._secret_allow_for(root))
        except Exception:  # a broken setting must not weaken the scan
            logger.warning("secret allow list failed for %s", root, exc_info=True)
            return ()

    def _limit(self, root: Path) -> int:
        """The file limit for ``root``: its own setting, else the engine's."""
        if self._max_files_for is not None:
            try:
                return max(1, int(self._max_files_for(root)))
            except Exception:  # a broken setting must not lift the guard
                logger.warning("max_files lookup failed for %s", root, exc_info=True)
        return self._max_files

    def _protected(self, root: Path, snapshot: RepositorySnapshot) -> str | None:
        name = snapshot.branch.name
        if self._is_protected is None or name is None:
            return None
        try:
            return name if self._is_protected(root, name) else None
        except Exception:  # unknown policy: refuse rather than guess
            logger.warning("protection check failed for %s", root, exc_info=True)
            return name

    # -- the cycle -------------------------------------------------------------
    def _holds(self, root: Path) -> bool:
        if self._hold_for is None:
            return False
        try:
            return bool(self._hold_for(root))
        except Exception:  # unknown policy: hold rather than commit
            logger.warning("approval policy failed for %s", root, exc_info=True)
            return True

    def _cycle(
        self,
        root: Path,
        only: frozenset[str] | None = None,
        approval: Approval | None = None,
    ) -> CommitResult:
        snapshot = analyze_repository(root)
        if snapshot.blockers:
            return self._result(
                _Plan(root),
                Outcome.SKIPPED,
                Reason.BLOCKED,
                "; ".join(snapshot.blockers),
            )
        if approval is not None and snapshot.branch.name != approval.branch:
            return self._result(
                _Plan(root, branch=snapshot.branch.name),
                Outcome.SKIPPED,
                Reason.CONCURRENT_CHANGE,
                f"the branch changed since the proposal "
                f"(was {approval.branch!r}, now {snapshot.branch.name!r})",
            )

        selection = select_files(snapshot)
        if only is not None:
            selection = Selection(
                tuple(f for f in selection.selected if f.path in only),
                selection.skipped,
            )
        if not selection.selected:
            only_user = any(
                r == "already staged by the user" for _, r in selection.skipped
            )
            return self._result(
                _Plan(root, skipped=selection.skipped),
                Outcome.NOTHING_TO_COMMIT,
                Reason.ONLY_USER_STAGED if only_user else Reason.NO_CHANGES,
                "",
            )
        protected = self._protected(root, snapshot)
        if protected is not None:
            return self._result(
                _Plan(root, skipped=selection.skipped, branch=protected),
                Outcome.SKIPPED,
                Reason.PROTECTED_BRANCH,
                f"branch {protected!r} is protected; commit on another branch",
            )
        limit = self._limit(root)
        if len(selection.selected) > limit:
            return self._result(
                _Plan(root, skipped=selection.skipped),
                Outcome.SKIPPED,
                Reason.TOO_MANY_FILES,
                f"{len(selection.selected)} files exceed the limit of {limit}",
            )

        paths = tuple(f.path for f in selection.selected)
        user_paths = tuple(sorted(_staged_paths(snapshot)))
        user_entries = self._index_entries(root, user_paths)

        try:
            return self._stage_and_commit(
                root,
                snapshot,
                paths,
                user_paths,
                user_entries,
                selection.skipped,
                approval,
            )
        except _Stop as stop:
            return stop.result

    def _stage_and_commit(
        self,
        root: Path,
        snapshot: RepositorySnapshot,
        paths: tuple[str, ...],
        user_paths: tuple[str, ...],
        user_entries: str,
        skipped: tuple[tuple[str, str], ...],
        approval: Approval | None = None,
    ) -> CommitResult:
        plan = _Plan(root, paths, skipped, snapshot.branch.name)

        # Last look, right before touching the index: none of our paths may have
        # been staged by the user in the meantime. Nothing of ours is staged yet.
        if self._staged_now(root, paths):
            return self._result(
                plan,
                Outcome.SKIPPED,
                Reason.CONCURRENT_CHANGE,
                "files were staged by the user while the engine was working",
            )

        added = self._git(
            root,
            [
                "--literal-pathspecs",
                "add",
                "--pathspec-from-file=-",
                "--pathspec-file-nul",
            ],
            input_text=_nul_join(paths),
        )
        if added.returncode != 0:
            detail = _tail(added.stderr)
            if "index.lock" in detail:
                raise self._abort(
                    plan, Outcome.SKIPPED, Reason.BLOCKED, "index is locked"
                )
            raise self._abort(
                plan, Outcome.FAILED, Reason.GIT_FAILED, f"git add failed: {detail}"
            )

        after = analyze_repository(root)
        expected = set(paths) | _staged_paths(snapshot)
        problem = self._state_problem(snapshot, after, expected)
        if problem:
            raise self._abort(plan, Outcome.SKIPPED, Reason.CONCURRENT_CHANGE, problem)
        if self._index_entries(root, user_paths) != user_entries:
            raise self._abort(
                plan,
                Outcome.SKIPPED,
                Reason.CONCURRENT_CHANGE,
                "the user's staged changes were modified",
            )

        digest = self._content_digest(root, paths)
        if approval is not None and digest != approval.content_digest:
            raise self._abort(
                plan,
                Outcome.SKIPPED,
                Reason.CONCURRENT_CHANGE,
                "the files changed since the commit was proposed",
            )

        summary = read_staged_diff(root, paths, max_content_files=self._limit(root))
        if not summary.files:
            raise self._abort(
                plan, Outcome.NOTHING_TO_COMMIT, Reason.NO_CHANGES, "nothing staged"
            )

        markers = _conflict_markers(summary)
        if markers:
            raise self._abort(
                plan,
                Outcome.SKIPPED,
                Reason.BLOCKED,
                f"unresolved conflict markers in {', '.join(markers[:4])}",
            )
        findings, unverifiable = _inspect(summary, self._secret_allow(root))
        if findings:
            raise self._abort(
                plan,
                Outcome.SKIPPED,
                Reason.POSSIBLE_SECRET,
                _describe_findings(findings),
                findings=tuple(findings),
            )
        if unverifiable:
            raise self._abort(
                plan,
                Outcome.SKIPPED,
                Reason.UNVERIFIABLE_CONTENT,
                f"cannot inspect: {', '.join(unverifiable)}",
            )

        if approval is not None:
            message = approval.message  # exactly what the user was shown
        else:
            summary = add_touched_definitions(summary, root)
            message = generate_commit_message(
                summary, generator=self._pick_generator(root)
            )
        fingerprint = self._fingerprint(root, snapshot, paths)
        if self._is_duplicate is not None and self._is_duplicate(fingerprint):
            raise self._abort(
                plan,
                Outcome.SKIPPED,
                Reason.DUPLICATE,
                "this change set was already committed",
                message=message,
                fingerprint=fingerprint,
            )
        if self._dry_run:
            raise self._abort(
                plan,
                Outcome.DRY_RUN,
                None,
                "dry run: nothing was committed",
                message=message,
                fingerprint=fingerprint,
            )
        if approval is None and self._holds(root):
            raise self._abort(
                plan,
                Outcome.HELD,
                None,
                "waiting for your approval (gitgatekeeper pending)",
                message=message,
                fingerprint=fingerprint,
                content_digest=digest,
            )

        # --literal-pathspecs matters: without it a file named ":!x" or ":(top)y"
        # is read as pathspec syntax and can drag the user's staged files in.
        # --only is what ``git commit -- <paths>`` does anyway; it is spelled out
        # so the intent (leave everything else in the index alone) is explicit.
        args = [
            "--literal-pathspecs",
            "commit",
            "--quiet",
            "--only",
            "-m",
            message.header,
        ]
        if message.body:
            args += ["-m", message.body]
        args += ["--pathspec-from-file=-", "--pathspec-file-nul"]
        done = self._git(
            root, args, input_text=_nul_join(paths), timeout=COMMIT_TIMEOUT_SECONDS
        )
        if done.returncode != 0:
            raise self._abort(
                plan,
                Outcome.FAILED,
                Reason.COMMIT_REJECTED,
                f"git commit failed: {_tail(done.stderr or done.stdout)}",
                message=message,
                fingerprint=fingerprint,
            )

        warnings = self._verify_commit(root, snapshot, paths, user_paths, user_entries)
        new_head = self._rev_parse(root, "HEAD")
        logger.info(
            "commit created repo=%s commit=%s files=%d header=%r",
            root,
            new_head,
            len(paths),
            message.header,
        )
        return self._result(
            plan,
            Outcome.COMMITTED,
            None,
            "",
            commit=new_head,
            message=message,
            warnings=tuple(warnings),
            fingerprint=fingerprint,
            content_digest=digest,
        )

    def _abort(
        self,
        plan: _Plan,
        outcome: Outcome,
        reason: Reason | None,
        detail: str,
        **extra: Any,
    ) -> _Stop:
        """Undo the engine's own staging and build the result that ends the cycle."""
        warnings = tuple(extra.pop("warnings", ()))
        if not self._unstage(plan.root, plan.paths):
            warnings += ("could not unstage the engine's own changes",)
        return _Stop(
            self._result(plan, outcome, reason, detail, warnings=warnings, **extra)
        )

    @staticmethod
    def _result(
        plan: _Plan,
        outcome: Outcome,
        reason: Reason | None,
        detail: str,
        *,
        commit: str | None = None,
        message: CommitMessage | None = None,
        findings: tuple[SecretFinding, ...] = (),
        warnings: tuple[str, ...] = (),
        fingerprint: str | None = None,
        content_digest: str | None = None,
    ) -> CommitResult:
        if outcome in (Outcome.SKIPPED, Outcome.FAILED):
            logger.warning(
                "commit cycle %s repo=%s reason=%s detail=%s",
                outcome.value,
                plan.root,
                reason.value if reason else "-",
                detail,
            )
        return CommitResult(
            outcome,
            plan.root,
            reason,
            detail,
            commit=commit,
            message=message,
            files=plan.paths,
            skipped_files=plan.skipped,
            findings=findings,
            warnings=warnings,
            fingerprint=fingerprint,
            branch=plan.branch,
            content_digest=content_digest,
        )

    # -- verification ----------------------------------------------------------
    @staticmethod
    def _state_problem(
        before: RepositorySnapshot, after: RepositorySnapshot, expected_staged: set[str]
    ) -> str | None:
        if after.blockers:
            return "; ".join(after.blockers)
        if (
            after.branch.oid != before.branch.oid
            or after.branch.name != before.branch.name
        ):
            return "HEAD moved while the engine was working"
        staged = _staged_paths(after)
        if staged != expected_staged:
            extra = sorted(staged - expected_staged)
            missing = sorted(expected_staged - staged)
            return (
                f"index differs from the plan (unexpected: {extra}, missing: {missing})"
            )
        return None

    def _verify_commit(
        self,
        root: Path,
        snapshot: RepositorySnapshot,
        paths: tuple[str, ...],
        user_paths: tuple[str, ...],
        user_entries: str,
    ) -> list[str]:
        """Check the finished commit; problems become warnings (it cannot be undone)."""
        warnings: list[str] = []
        new_head = self._rev_parse(root, "HEAD")
        if new_head is None or new_head == snapshot.branch.oid:
            warnings.append("HEAD did not advance after committing")
            return warnings
        if snapshot.branch.oid is not None:
            parent = self._rev_parse(root, "HEAD^")
            if parent != snapshot.branch.oid:
                warnings.append("the new commit's parent is not the previous HEAD")
        listed = self._git(
            root,
            [
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                "-z",
                "--root",
                "HEAD",
            ],
        )
        if listed.returncode == 0:
            committed = {p for p in listed.stdout.split("\0") if p}
            if committed != set(paths):
                warnings.append(
                    "the commit's files differ from the plan "
                    f"(extra: {sorted(committed - set(paths))}, "
                    f"missing: {sorted(set(paths) - committed)})"
                )
        if self._index_entries(root, user_paths) != user_entries:
            warnings.append("the user's staged changes changed during the commit")
        for warning in warnings:
            logger.warning("commit verification: %s (repo=%s)", warning, root)
        return warnings

    # -- git helpers -----------------------------------------------------------
    def _git(
        self,
        root: Path,
        args: list[str],
        *,
        input_text: str | None = None,
        timeout: float = GIT_WRITE_TIMEOUT_SECONDS,
    ) -> subprocess.CompletedProcess[str]:
        return run_git(args, cwd=root, input_text=input_text, timeout=timeout)

    def _rev_parse(self, root: Path, rev: str) -> str | None:
        result = self._git(root, ["rev-parse", "--verify", "--quiet", rev])
        return result.stdout.strip() or None if result.returncode == 0 else None

    def _query_paths(self, root: Path, args: list[str], paths: tuple[str, ...]) -> str:
        """Run a read-only command limited to ``paths`` and join its output.

        Only ``add``, ``commit`` and ``reset`` accept ``--pathspec-from-file``,
        so these queries pass the paths as arguments, in batches.
        """
        output: list[str] = []
        for start in range(0, len(paths), _QUERY_BATCH):
            batch = paths[start : start + _QUERY_BATCH]
            result = self._git(root, ["--literal-pathspecs", *args, "--", *batch])
            if result.returncode != 0:
                raise GitError(f"git {args[0]} failed: {_tail(result.stderr)}")
            output.append(result.stdout)
        return "".join(output)

    def _index_entries(self, root: Path, paths: tuple[str, ...]) -> str:
        """Mode, object id and stage of ``paths`` in the index (``""`` if none)."""
        return self._query_paths(root, ["ls-files", "-s", "-z"], paths)

    def _staged_now(self, root: Path, paths: tuple[str, ...]) -> bool:
        out = self._query_paths(root, ["diff", "--cached", "--name-only", "-z"], paths)
        return bool(out.strip("\0"))

    def _fingerprint(
        self, root: Path, snapshot: RepositorySnapshot, paths: tuple[str, ...]
    ) -> str:
        digest = hashlib.sha256()
        digest.update((snapshot.branch.oid or "unborn").encode())
        digest.update(b"\0")
        digest.update(
            self._index_entries(root, tuple(sorted(paths))).encode(
                "utf-8", "surrogateescape"
            )
        )
        return digest.hexdigest()

    def _content_digest(self, root: Path, paths: tuple[str, ...]) -> str:
        """Hash of the staged content of ``paths``; independent of HEAD."""
        entries = self._index_entries(root, tuple(sorted(paths)))
        return hashlib.sha256(entries.encode("utf-8", "surrogateescape")).hexdigest()

    def _unstage(self, root: Path, paths: tuple[str, ...]) -> bool:
        """Undo the engine's own ``git add`` for ``paths`` (index only)."""
        try:
            result = self._git(
                root,
                [
                    "--literal-pathspecs",
                    "reset",
                    "--quiet",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                ],
                input_text=_nul_join(paths),
            )
        except GitError:
            logger.exception("could not unstage %d paths in %s", len(paths), root)
            return False
        if result.returncode != 0:
            logger.error("git reset failed in %s: %s", root, _tail(result.stderr))
            return False
        return True


def _allowed(path: str, patterns: Sequence[str]) -> bool:
    return any(
        fnmatchcase(path, p) or (p.endswith("/") and path.startswith(p))
        for p in patterns
    )


def _inspect(
    summary: DiffSummary, allow: Sequence[str] = ()
) -> tuple[list[SecretFinding], list[str]]:
    """Scan added lines for secrets; list files whose content could not be read."""
    findings: list[SecretFinding] = []
    unverifiable: list[str] = []
    for file in summary.files:
        if file.sensitive:
            findings.append(SecretFinding(file.path, "sensitive-file-name"))
            continue
        if file.binary:
            continue
        truncated = file.added is not None and len(file.added_lines) < file.added
        if (not file.content_read or truncated) and not is_lockfile(file.path):
            unverifiable.append(file.path)
            continue
        # A lockfile too big to read whole is machine-written: vet what was read.
        findings.extend(
            scan_lines(
                file.path,
                file.added_lines,
                file.added_line_numbers,
                allow_hardcoded=_allowed(file.path, allow),
            )
        )
    return findings, unverifiable


_CONFLICT_START = re.compile(r"^<{7}(?:\s.*)?$")
_CONFLICT_END = re.compile(r"^>{7}(?:\s.*)?$")


def _conflict_markers(summary: DiffSummary) -> list[str]:
    """``path:line`` of each file that adds a ``<<<<<<<`` ... ``>>>>>>>`` block."""
    found: list[str] = []
    for file in summary.files:
        if file.binary or not file.content_read:
            continue
        numbers = file.added_line_numbers
        known = len(numbers) == len(file.added_lines)
        start: int | None = None
        for index, line in enumerate(file.added_lines):
            if start is None and _CONFLICT_START.match(line):
                start = numbers[index] if known else 0
            elif start is not None and _CONFLICT_END.match(line):
                found.append(f"{file.path}:{start}" if known else file.path)
                break
    return found


def _describe_findings(findings: list[SecretFinding], limit: int = 4) -> str:
    """Where to look (file:line and rule), never the matched text."""
    ordered = sorted(findings, key=lambda f: (f.path, f.line or 0, f.rule))
    shown = "; ".join(f.describe() for f in ordered[:limit])
    more = len(ordered) - limit
    suffix = f"; and {more} more" if more > 0 else ""
    return f"possible secret in staged changes: {shown}{suffix}"


def _nul_join(paths: tuple[str, ...]) -> str:
    return "".join(f"{p}\0" for p in paths)


def _tail(text: str) -> str:
    text = text.strip()
    return text if len(text) <= _STDERR_TAIL else "..." + text[-_STDERR_TAIL:]
