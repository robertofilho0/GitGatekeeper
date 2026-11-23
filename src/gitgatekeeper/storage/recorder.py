"""Connects the commit and push engines to the history database.

Design rule: the history must never get in the way of the work, and must never
widen what GitGatekeeper is allowed to do. So when the database misbehaves:

* recording is best-effort (logged, never raised);
* ``is_duplicate`` answers "not a duplicate" (the working tree itself already
  prevents most repeats, and refusing to commit would be the worse failure);
* ``owns_commit`` answers "not ours", so the push engine refuses to publish
  commits it cannot vouch for.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from gitgatekeeper.core.commit_engine import CommitResult, Outcome
from gitgatekeeper.core.push_engine import PushOutcome, PushResult
from gitgatekeeper.storage.history import HistoryStore

logger = logging.getLogger(__name__)

PRUNE_EVERY = 200  # events written between two prunes
KEEP_EVENTS = 10_000


class HistoryRecorder:
    def __init__(self, store: HistoryStore, *, keep_events: int = KEEP_EVENTS) -> None:
        self._store = store
        self._keep_events = keep_events
        self._since_prune = 0

    # -- callbacks for the engines --
    def owns_commit(self, oid: str) -> bool:
        """For ``PushEngine(owns_commit=...)``: did GitGatekeeper create this commit?"""
        try:
            return self._store.owns_commit(oid)
        except Exception:
            logger.exception("history lookup failed; treating commit as not ours")
            return False

    def is_duplicate(self, fingerprint: str) -> bool:
        """For ``CommitEngine(is_duplicate=...)``: was this change set committed?"""
        try:
            return self._store.has_fingerprint(fingerprint)
        except Exception:
            logger.exception("history lookup failed; treating change set as new")
            return False

    # -- recording --
    def record_commit(self, project: str, result: CommitResult) -> bool:
        """Store a commit cycle's outcome. Returns False if recording failed."""
        try:
            self._store.add_event(
                project=project,
                kind="commit",
                outcome=result.outcome.value,
                reason=result.reason.value if result.reason else None,
                detail=result.detail,
                commit_oid=result.commit,
            )
            if (
                result.outcome is Outcome.COMMITTED
                and result.commit
                and result.message
                and result.fingerprint
            ):
                message = result.message
                self._store.add_commit(
                    project=project,
                    repo=result.repo,
                    oid=result.commit,
                    branch=result.branch,
                    type=message.type.value,
                    scope=message.scope,
                    subject=message.subject,
                    body=message.body,
                    confidence=message.confidence.value,
                    files=result.files,
                    fingerprint=result.fingerprint,
                )
            self._maybe_prune()
            return True
        except Exception:
            logger.exception("could not record commit result for %s", project)
            return False

    def record_held(self, project: str, results: Sequence[CommitResult]) -> int:
        """Keep the commits the engine prepared and is holding for approval.

        Returns how many are new. A change set that is already waiting (or was
        rejected) is not recorded again, so a repeated cycle stays quiet. The
        waiting proposals of the repository that are no longer current are
        closed as stale.
        """
        held = [
            r
            for r in results
            if r.outcome is Outcome.HELD and r.message and r.content_digest
        ]
        if not held:
            return 0
        added = 0
        try:
            for result in held:
                message = result.message
                assert message is not None and result.content_digest is not None
                found = self._store.add_pending(
                    project=project,
                    repo=result.repo,
                    branch=result.branch,
                    type=message.type.value,
                    scope=message.scope,
                    subject=message.subject,
                    body=message.body,
                    confidence=message.confidence.value,
                    files=result.files,
                    content_digest=result.content_digest,
                )
                if found is None:
                    continue
                added += 1
                self._store.add_event(
                    project=project,
                    kind="commit",
                    outcome=Outcome.HELD.value,
                    detail=f"#{found} {message.header} ({len(result.files)} files)",
                )
            self._store.stale_pending(
                held[0].repo, [r.content_digest for r in held if r.content_digest]
            )
            self._maybe_prune()
        except Exception:
            logger.exception("could not record held commits for %s", project)
        return added

    def record_clean(self, repo: Path) -> None:
        """The repository has nothing left to commit: close its proposals."""
        try:
            self._store.stale_pending(repo, [], "the changes are gone")
        except Exception:
            logger.exception("could not close the proposals of %s", repo)

    def record_push(self, project: str, result: PushResult) -> bool:
        """Store a push cycle's outcome and mark the commits it published."""
        try:
            self._store.add_event(
                project=project,
                kind="push",
                outcome=result.outcome.value,
                reason=result.reason.value if result.reason else None,
                detail=result.detail,
                commit_oid=result.head,
            )
            if (
                result.outcome is PushOutcome.PUSHED
                and result.remote
                and result.remote_ref
            ):
                self._store.mark_pushed(
                    result.repo,
                    result.commits,
                    remote=result.remote,
                    ref=result.remote_ref,
                )
            self._maybe_prune()
            return True
        except Exception:
            logger.exception("could not record push result for %s", project)
            return False

    def _maybe_prune(self) -> None:
        self._since_prune += 1
        if self._since_prune >= PRUNE_EVERY:
            self._since_prune = 0
            self._store.prune_events(self._keep_events)
