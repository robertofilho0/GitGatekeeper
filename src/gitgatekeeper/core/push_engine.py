"""Push Engine: sends the current branch to its configured upstream, safely.

What it guarantees:

* **No forced updates, ever.** The refspec is built here as ``<commit>:<ref>``
  with no ``+``, so a configured ``remote.*.push = +refs/...`` cannot turn it
  into a force push, and the remote simply refuses anything that is not a
  fast-forward. There is no ``--force`` or ``--force-with-lease`` anywhere.
* **Your remote setup is respected, never changed.** It pushes to the upstream
  the branch already has. It does not set one (``push -u``), add remotes or
  touch credentials or any other configuration.
* **No prompts.** The process has no terminal and no stdin, and askpass helpers
  are disabled, so a missing credential is a failed push, not a hung service.
  Credential helpers you already configured still work.
* **Local work is never touched.** A failed push leaves every local commit and
  file exactly as it was; the next cycle simply tries again.
* **Secrets stay out of logs.** Credentials embedded in remote URLs are masked
  in every message.

Which commits may be pushed is the caller's policy: ``owns_commit`` lets the
orchestrator refuse to publish commits GitGatekeeper did not create.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from gitgatekeeper.core.locking import LockHeldError, RepositoryLock
from gitgatekeeper.git.analyzer import analyze_repository
from gitgatekeeper.git.repository import GitError, find_repository_root, run_git

logger = logging.getLogger(__name__)

PUSH_TIMEOUT_SECONDS = 120.0
GIT_QUERY_TIMEOUT_SECONDS = 15.0
MAX_COMMITS_LISTED = 500
_DETAIL_LIMIT = 500

# Disable every non-terminal way a credential prompt could appear.
_NO_PROMPT_ENV = {
    "GIT_ASKPASS": "",
    "SSH_ASKPASS": "",
    "SSH_ASKPASS_REQUIRE": "never",
    "GCM_INTERACTIVE": "never",
}

NO_PROMPT_ENV = (
    _NO_PROMPT_ENV  # public alias for read-only probes (gitgatekeeper check)
)

_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@'\"]+@")


class PushOutcome(StrEnum):
    PUSHED = "pushed"
    NOTHING_TO_PUSH = "nothing-to-push"
    SKIPPED = "skipped"
    FAILED = "failed"


class PushReason(StrEnum):
    NO_UPSTREAM = "no-upstream"
    BEHIND = "behind-upstream"
    BLOCKED = "blocked"
    LOCKED = "locked"
    FOREIGN_COMMITS = "foreign-commits"
    PROTECTED_BRANCH = "protected-branch"
    UNPUBLISHED_SUBMODULE = "unpublished-submodule"
    REJECTED = "rejected"
    AUTH_FAILED = "auth-failed"
    NETWORK = "network"
    TIMEOUT = "timeout"
    GIT_FAILED = "git-failed"


@dataclass(frozen=True, slots=True)
class PushResult:
    outcome: PushOutcome
    repo: Path
    reason: PushReason | None = None
    detail: str = ""
    branch: str | None = None
    remote: str | None = None
    remote_ref: str | None = None  # e.g. "refs/heads/main"
    head: str | None = None  # the commit that was (or would have been) pushed
    commits: tuple[str, ...] = ()  # commits sent, newest first
    warnings: tuple[str, ...] = ()

    @property
    def pushed(self) -> bool:
        return self.outcome is PushOutcome.PUSHED


def mask_url_credentials(text: str) -> str:
    """Replace ``user:token@`` in any URL inside ``text`` with ``***@``."""
    return _URL_CREDENTIALS.sub(r"\1***@", text)


def redact(text: str) -> str:
    """Mask URL credentials and shorten the text for results and logs."""
    text = mask_url_credentials(text.strip())
    return text if len(text) <= _DETAIL_LIMIT else "..." + text[-_DETAIL_LIMIT:]


_AUTH_HINTS = (
    "permission denied",
    "authentication failed",
    "could not read username",
    "could not read password",
    "terminal prompts disabled",
    "host key verification failed",
    "invalid credentials",
    "access denied",
    "returned error: 401",
    "returned error: 403",
    "repository not found",
)
_NETWORK_HINTS = (
    "could not resolve host",
    "connection refused",
    "connection timed out",
    "connection reset",
    "network is unreachable",
    "operation timed out",
    "failed to connect",
    "unable to access",
    "early eof",
    "the remote end hung up",
    "temporary failure in name resolution",
)
_REJECTED_HINTS = (
    "rejected",
    "non-fast-forward",
    "fetch first",
    "declined",
    "protected branch",
    "failed to push some refs",
)


def classify_failure(output: str) -> PushReason:
    """Map Git's error text to a reason (auth, network, rejection or other)."""
    text = output.lower()
    if "submodule paths contain changes" in text:  # also says "hung up": check first
        return PushReason.UNPUBLISHED_SUBMODULE
    if any(hint in text for hint in _AUTH_HINTS):
        return PushReason.AUTH_FAILED
    if any(hint in text for hint in _NETWORK_HINTS):
        return PushReason.NETWORK
    if any(hint in text for hint in _REJECTED_HINTS):
        return PushReason.REJECTED
    return PushReason.GIT_FAILED


class PushEngine:
    def __init__(
        self,
        *,
        lock_dir: Path,
        owns_commit: Callable[[str], bool] | None = None,
        is_protected: Callable[[Path, str], bool] | None = None,
        timeout: float = PUSH_TIMEOUT_SECONDS,
    ) -> None:
        """
        ``owns_commit(oid)`` tells whether GitGatekeeper created a commit. When given,
        a push is refused if any commit about to be published is not owned, so
        the user's own unpublished work is never sent as a side effect. When
        ``None`` every commit ahead of the upstream is pushed.
        """
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._lock_dir = lock_dir
        self._owns_commit = owns_commit
        self._is_protected = is_protected
        self._timeout = timeout

    def run(self, repo: Path) -> PushResult:
        """Run one push cycle for ``repo``. Never raises for Git problems."""
        try:
            root = find_repository_root(repo)
            if root is None:
                return PushResult(
                    PushOutcome.FAILED,
                    repo,
                    PushReason.GIT_FAILED,
                    f"not a Git repository: {repo}",
                )
            try:
                with RepositoryLock(self._lock_dir, root, purpose="push"):
                    return self._cycle(root)
            except LockHeldError as exc:
                return PushResult(
                    PushOutcome.SKIPPED, root, PushReason.LOCKED, str(exc)
                )
        except (GitError, OSError) as exc:
            logger.error("push cycle failed for %s: %s", repo, redact(str(exc)))
            return PushResult(
                PushOutcome.FAILED, repo, PushReason.GIT_FAILED, redact(str(exc))
            )

    # -- the cycle -------------------------------------------------------------
    def _cycle(self, root: Path) -> PushResult:
        snapshot = analyze_repository(root)
        branch = snapshot.branch

        # Operations in progress and a detached HEAD mean the history is in flux.
        # A stuck index.lock is irrelevant here: pushing never touches the index.
        blockers = [f"{op.value} in progress" for op in snapshot.operations]
        if branch.detached:
            blockers.append("HEAD is detached")
        if blockers:
            return self._skip(root, PushReason.BLOCKED, "; ".join(blockers))

        if branch.unborn or branch.oid is None or branch.name is None:
            return PushResult(
                PushOutcome.NOTHING_TO_PUSH, root, detail="no commits yet"
            )

        target = self._upstream_target(root, branch.name)
        if isinstance(target, str):
            return self._skip(root, PushReason.NO_UPSTREAM, target, branch.name)
        remote, remote_ref = target

        if self._is_protected is not None:
            published = remote_ref.removeprefix("refs/heads/")
            for name in (branch.name, published):
                if self._is_protected(root, name):
                    return self._skip(
                        root,
                        PushReason.PROTECTED_BRANCH,
                        f"branch {name!r} is protected; "
                        "GitGatekeeper never pushes to it",
                        branch.name,
                        remote,
                        remote_ref,
                    )

        if branch.ahead is None:
            return self._skip(
                root,
                PushReason.NO_UPSTREAM,
                "the upstream branch does not exist locally (never fetched or gone)",
                branch.name,
                remote,
                remote_ref,
            )
        if branch.ahead == 0:
            return PushResult(
                PushOutcome.NOTHING_TO_PUSH,
                root,
                branch=branch.name,
                remote=remote,
                remote_ref=remote_ref,
                head=branch.oid,
            )

        if branch.behind:
            return self._skip(
                root,
                PushReason.BEHIND,
                f"local branch is {branch.behind} commit(s) behind {branch.upstream} "
                "(as of the last fetch); integrate them before pushing",
                branch.name,
                remote,
                remote_ref,
            )
        commits = self._commits_ahead(root, branch.oid)
        if self._owns_commit is not None:
            foreign = [c for c in commits if not self._owns_commit(c)]
            if foreign:
                return self._skip(
                    root,
                    PushReason.FOREIGN_COMMITS,
                    f"{len(foreign)} unpushed commit(s) were not created by "
                    "GitGatekeeper "
                    f"(first: {foreign[0][:12]}); push them yourself",
                    branch.name,
                    remote,
                    remote_ref,
                )
        return self._push(root, branch.name, branch.oid, remote, remote_ref, commits)

    def _push(
        self,
        root: Path,
        branch: str,
        oid: str,
        remote: str,
        remote_ref: str,
        commits: tuple[str, ...],
    ) -> PushResult:
        def result(
            outcome: PushOutcome,
            reason: PushReason | None = None,
            detail: str = "",
            warnings: tuple[str, ...] = (),
        ) -> PushResult:
            return PushResult(
                outcome,
                root,
                reason,
                detail,
                branch,
                remote,
                remote_ref,
                oid,
                commits if outcome is PushOutcome.PUSHED else (),
                warnings,
            )

        # An exact commit and a refspec without "+": never a forced update, and
        # the commit pushed is the one that was checked, even if HEAD moves.
        # recurseSubmodules=check never publishes a submodule's own work (that is
        # not GitGatekeeper's to send) and refuses a commit that points at one that
        # was never published; a user-configured "on-demand" is overridden.
        args = [
            "-c",
            "push.recurseSubmodules=check",
            "push",
            "--no-follow-tags",
            remote,
            f"{oid}:{remote_ref}",
        ]
        try:
            done = run_git(
                args,
                cwd=root,
                input_text="",
                timeout=self._timeout,
                new_session=True,
                extra_env=_NO_PROMPT_ENV,
            )
        except GitError as exc:
            detail = redact(str(exc))
            logger.warning("push timed out or could not run in %s: %s", root, detail)
            timed_out = "timed out" in detail
            return result(
                PushOutcome.FAILED,
                PushReason.TIMEOUT if timed_out else PushReason.GIT_FAILED,
                detail,
            )

        if done.returncode != 0:
            output = redact(done.stderr or done.stdout)
            reason = classify_failure(output)
            logger.warning(
                "push failed repo=%s remote=%s reason=%s: %s",
                root,
                remote,
                reason.value,
                output,
            )
            return result(PushOutcome.FAILED, reason, output)

        warnings: list[str] = []
        if self._tracking_oid(root, branch) != oid:
            warnings.append(
                "the remote-tracking branch does not point at the pushed commit"
            )
        logger.info(
            "push done repo=%s remote=%s ref=%s commits=%d",
            root,
            remote,
            remote_ref,
            len(commits),
        )
        return result(PushOutcome.PUSHED, warnings=tuple(warnings))

    # -- git helpers -----------------------------------------------------------
    @staticmethod
    def _skip(
        root: Path,
        reason: PushReason,
        detail: str,
        branch: str | None = None,
        remote: str | None = None,
        remote_ref: str | None = None,
    ) -> PushResult:
        logger.warning(
            "push skipped repo=%s reason=%s detail=%s", root, reason.value, detail
        )
        return PushResult(
            PushOutcome.SKIPPED,
            root,
            reason,
            detail,
            branch=branch,
            remote=remote,
            remote_ref=remote_ref,
        )

    @staticmethod
    def _config(root: Path, key: str) -> str | None:
        result = run_git(
            ["config", "--get", key], cwd=root, timeout=GIT_QUERY_TIMEOUT_SECONDS
        )
        value = result.stdout.strip()
        return value if result.returncode == 0 and value else None

    def _upstream_target(self, root: Path, branch: str) -> tuple[str, str] | str:
        """The configured ``(remote, ref)`` of ``branch``, or why there is none."""
        remote = self._config(root, f"branch.{branch}.remote")
        merge = self._config(root, f"branch.{branch}.merge")
        if remote is None or merge is None:
            return f"branch {branch!r} has no upstream configured"
        if remote == ".":
            return f"the upstream of {branch!r} is a local branch, not a remote"
        if not merge.startswith("refs/heads/"):
            return f"unsupported upstream ref {merge!r}"
        return remote, merge

    @staticmethod
    def _commits_ahead(root: Path, oid: str) -> tuple[str, ...]:
        result = run_git(
            [
                "rev-list",
                f"--max-count={MAX_COMMITS_LISTED}",
                oid,
                "--not",
                "@{upstream}",
            ],
            cwd=root,
            timeout=GIT_QUERY_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise GitError(f"git rev-list failed: {redact(result.stderr)}")
        return tuple(result.stdout.split())

    @staticmethod
    def _tracking_oid(root: Path, branch: str) -> str | None:
        result = run_git(
            ["rev-parse", "--verify", "--quiet", f"{branch}@{{upstream}}"],
            cwd=root,
            timeout=GIT_QUERY_TIMEOUT_SECONDS,
        )
        return result.stdout.strip() or None if result.returncode == 0 else None
