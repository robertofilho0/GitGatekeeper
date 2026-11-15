"""Connects the commit and push engines to the history database.

Design rule: the history must never get in the way of the work, and must never
widen what GitPilot is allowed to do. So when the database misbehaves:

* recording is best-effort (logged, never raised);
* ``is_duplicate`` answers "not a duplicate" (the working tree itself already
  prevents most repeats, and refusing to commit would be the worse failure);
* ``owns_commit`` answers "not ours", so the push engine refuses to publish
  commits it cannot vouch for.
"""

from __future__ import annotations

import logging

from gitpilot.core.commit_engine import CommitResult, Outcome
from gitpilot.core.push_engine import PushOutcome, PushResult
from gitpilot.storage.history import HistoryStore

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
        """For ``PushEngine(owns_commit=...)``: did GitPilot create this commit?"""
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
