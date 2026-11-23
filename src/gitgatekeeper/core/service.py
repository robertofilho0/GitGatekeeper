"""The GitGatekeeper service: watches projects and runs the commit/push cycle.

Flow for each project::

    file change ─▶ monitor ─▶ inactivity detector ─(quiet for N minutes)─▶ cycle
    cycle: commit engine ─▶ [push engine if auto_push] ─▶ history

It runs in the foreground until :meth:`GitGatekeeperService.request_stop` is called
(the CLI wires that to SIGINT/SIGTERM). Running it in the background is the job
of a supervisor such as systemd, not of this class.

Restarts lose nothing: on start every project is scanned, and one with pending
changes (or, with auto-push, unpublished commits) is queued again as if it had
just been touched.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from datetime import time as clock_time
from fnmatch import fnmatchcase
from pathlib import Path

from gitgatekeeper.config import AppConfig, ProjectConfig
from gitgatekeeper.core.commit_engine import (
    Approval,
    CommitEngine,
    CommitResult,
    Grouper,
    Outcome,
    Reason,
)
from gitgatekeeper.core.detector import InactivityDetector
from gitgatekeeper.core.grouping import group_paths
from gitgatekeeper.core.inactivity import thresholds_from_config
from gitgatekeeper.core.instance import InstanceLock
from gitgatekeeper.core.monitor import (
    MonitoredProject,
    ProjectActivity,
    RepositoryMonitor,
)
from gitgatekeeper.core.push_engine import (
    PushEngine,
    PushOutcome,
    PushReason,
    PushResult,
)
from gitgatekeeper.git.analyzer import analyze_repository
from gitgatekeeper.git.models import FileStatus
from gitgatekeeper.git.repository import GitError
from gitgatekeeper.intelligence import CommitType, RuleBasedGenerator
from gitgatekeeper.intelligence.message import CommitMessage, Confidence
from gitgatekeeper.intelligence.profile import detect_profile
from gitgatekeeper.storage import (
    HistoryRecorder,
    HistoryStore,
    StorageError,
)

logger = logging.getLogger(__name__)


def _same_repo(configured: Path, root: Path) -> bool:
    try:
        return configured.resolve() == root.resolve()
    except OSError:
        return False


DB_FILE_NAME = "gitgatekeeper.db"
STATUS_FILE_NAME = "status.json"
DEFAULT_STATUS_INTERVAL_SECONDS = 5.0
# Waits (seconds) before each new attempt after a transient push failure.
DEFAULT_RETRY_DELAYS = (60.0, 300.0, 900.0, 1800.0, 1800.0, 1800.0)
TRANSIENT_PUSH_REASONS = frozenset({PushReason.NETWORK, PushReason.TIMEOUT})


class ServiceError(Exception):
    """The service cannot start (nothing to monitor, history unavailable...)."""


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _modified_since(root: Path, files: tuple[FileStatus, ...], since: datetime) -> bool:
    """True if any pending file was written at or after ``since``."""
    cutoff = since.timestamp()
    for item in files:
        try:
            if (root / item.path).stat().st_mtime >= cutoff:
                return True
        except OSError:
            continue  # deleted files carry no timestamp
    return False


def _describe_reload(
    added: tuple[str, ...], removed: tuple[str, ...], changed: tuple[str, ...]
) -> str:
    parts = [
        f"{label}: {', '.join(names)}"
        for label, names in (
            ("added", added),
            ("removed", removed),
            ("changed", changed),
        )
        if names
    ]
    return "; ".join(parts) or "settings updated"


def history_path(state_dir: Path) -> Path:
    return state_dir / DB_FILE_NAME


def status_path(state_dir: Path) -> Path:
    return state_dir / STATUS_FILE_NAME


@dataclass(frozen=True, slots=True)
class ReloadResult:
    """What a configuration reload did. On failure the old configuration stays."""

    ok: bool
    detail: str
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CycleReport:
    project: str
    commit: CommitResult
    push: PushResult | None
    commits: tuple[CommitResult, ...] = ()


class GitGatekeeperService:
    def __init__(
        self,
        config: AppConfig,
        *,
        state_dir: Path,
        store: HistoryStore | None = None,
        commit_engine: CommitEngine | None = None,
        push_engine: PushEngine | None = None,
        thresholds: Mapping[str, float] | None = None,
        debounce: float = 2.0,
        max_wait: float = 10.0,
        status_interval: float = DEFAULT_STATUS_INTERVAL_SECONDS,
        retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS,
        clock: Callable[[], datetime] = _local_now,
        config_loader: Callable[[], AppConfig] | None = None,
    ) -> None:
        self._config = config
        self._config_loader = config_loader
        self._fixed_thresholds = thresholds is not None
        self._reload_requested = threading.Event()
        self._reload_count = 0
        self._last_reload: dict[str, object] | None = None
        self._clock = clock
        self._state_dir = state_dir
        self._projects: dict[str, ProjectConfig] = {
            p.name: p for p in config.projects if p.enabled
        }
        if not self._projects:
            raise ServiceError("no enabled projects to monitor")
        if status_interval <= 0:
            raise ValueError("status_interval must be positive")
        self._debounce = debounce
        self._max_wait = max_wait
        self._status_interval = status_interval
        self._thresholds = dict(thresholds or thresholds_from_config(config))

        if store is None:
            try:
                store = HistoryStore.open(history_path(state_dir))
            except StorageError as exc:
                raise ServiceError(f"history database unavailable: {exc}") from exc
        self._store = store
        self._recorder = HistoryRecorder(store)
        locks = state_dir / "locks"
        self._commit_engine = commit_engine or CommitEngine(
            lock_dir=locks,
            is_duplicate=self._recorder.is_duplicate,
            generator_for=self._generator_for,
            is_protected=self._is_protected,
            grouper_for=self._grouper_for,
            max_files_for=self._max_files_for,
            secret_allow_for=self._secret_allow_for,
            hold_for=self._hold_for,
        )
        self._push_engine = push_engine or PushEngine(
            lock_dir=locks,
            owns_commit=self._recorder.owns_commit,
            is_protected=self._is_protected,
        )

        self._retry_delays = tuple(retry_delays)
        self._retry_lock = threading.Lock()
        self._retry_due: dict[str, tuple[float, int]] = {}  # name -> (when, attempt)
        self._retry_running: set[str] = set()
        self._retry_threads: list[threading.Thread] = []

        self._touched: dict[str, date] = {}  # project -> last day we saw activity
        self._daily_done: date | None = None
        self._daily_thread: threading.Thread | None = None

        self._stop = threading.Event()
        self._started_at: datetime | None = None
        self._monitor: RepositoryMonitor | None = None
        self._detector: InactivityDetector | None = None

    # -- lifecycle ---------------------------------------------------------------
    def request_stop(self) -> None:
        """Ask :meth:`run` to return. Safe from a signal handler or any thread."""
        self._stop.set()

    def request_reload(self) -> None:
        """Ask :meth:`run` to re-read the configuration. Safe in a signal handler."""
        self._reload_requested.set()

    def run(self) -> None:
        """Run until :meth:`request_stop`. Raises if another instance is running."""
        with InstanceLock(self._state_dir):
            self._stop.clear()
            self._started_at = datetime.now(UTC)
            try:
                self._start()
                self._write_status()
                while not self._stop.wait(self._status_interval):
                    if self._reload_requested.is_set():
                        self._reload_requested.clear()
                        self.reload()
                    self._write_status()
                    self._start_due_retries()
                    self._start_daily_commit()
            finally:
                self._shutdown()

    def _start(self) -> None:
        detector = InactivityDetector(
            {n: t for n, t in self._thresholds.items() if n in self._projects},
            self.process,
        )

        def on_activity(activity: ProjectActivity) -> None:
            self._touched[activity.project] = self._clock().date()
            detector.handle_activity(activity)

        monitor = RepositoryMonitor(
            [MonitoredProject(p.name, p.path) for p in self._projects.values()],
            on_activity,
            debounce=self._debounce,
            max_wait=self._max_wait,
        )
        detector.start()
        try:
            monitor.start()
        except BaseException:
            detector.stop()
            raise
        self._detector, self._monitor = detector, monitor
        for name, reason in monitor.errors.items():
            logger.error("cannot watch project %s: %s", name, reason)
        logger.info(
            "GitGatekeeper started: watching %s", ", ".join(monitor.watched_projects)
        )
        self._scan_pending(monitor.watched_projects)

    def _stop_watchers(self) -> None:
        monitor, detector = self._monitor, self._detector
        # Monitor first, so its last pending batch still reaches the detector;
        # the detector then lets any running cycle finish.
        if monitor is not None:
            monitor.stop()
        if detector is not None:
            detector.stop()
        self._monitor = self._detector = None

    def _shutdown(self) -> None:
        logger.info("GitGatekeeper stopping")
        self._stop_watchers()
        for thread in list(self._retry_threads):
            thread.join(timeout=5.0)
        if self._daily_thread is not None:
            self._daily_thread.join(timeout=5.0)
        with contextlib.suppress(OSError):
            status_path(self._state_dir).unlink()
        logger.info("GitGatekeeper stopped")

    # -- configuration reload ------------------------------------------------------
    def reload(self) -> ReloadResult:
        """Re-read the configuration file and apply it without a restart.

        Never raises for a bad file: the current configuration stays in force
        and the result says why. The outcome is also published in the status
        file so ``gitgatekeeper reload`` can report it.
        """
        try:
            result = self._reload()
        except Exception as exc:  # the service must survive any reload problem
            logger.exception("configuration reload failed")
            result = ReloadResult(False, f"reload failed: {exc}")
        self._reload_count += 1
        self._last_reload = {
            "seq": self._reload_count,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "ok": result.ok,
            "detail": result.detail,
        }
        if result.ok:
            logger.info("configuration reloaded: %s", result.detail)
        else:
            logger.error("configuration not reloaded: %s", result.detail)
        self._write_status()
        return result

    def _reload(self) -> ReloadResult:
        if self._config_loader is None:
            return ReloadResult(False, "this instance cannot reload its configuration")
        try:
            new = self._config_loader()
        except Exception as exc:
            return ReloadResult(False, f"cannot read the configuration: {exc}")
        enabled = {p.name: p for p in new.projects if p.enabled}
        if not enabled:
            return ReloadResult(
                False, "the configuration enables no project; keeping the current one"
            )
        if new == self._config:
            return ReloadResult(True, "nothing changed")

        old = self._projects
        added = tuple(sorted(set(enabled) - set(old)))
        removed = tuple(sorted(set(old) - set(enabled)))
        changed = tuple(
            sorted(n for n in set(enabled) & set(old) if enabled[n] != old[n])
        )
        thresholds = thresholds_from_config(new)
        if self._fixed_thresholds:  # explicit windows win; new projects use the config
            thresholds = {**thresholds, **self._thresholds}
        same_watch = {n: p.path for n, p in enabled.items()} == {
            n: p.path for n, p in old.items()
        } and {n: thresholds.get(n) for n in enabled} == {
            n: self._thresholds.get(n) for n in enabled
        }
        previous = (self._config, self._projects, self._thresholds)
        if same_watch:  # only settings changed: nothing to re-watch
            self._config, self._projects, self._thresholds = new, enabled, thresholds
        else:
            self._stop_watchers()
            self._config, self._projects, self._thresholds = new, enabled, thresholds
            try:
                self._start()
            except Exception as exc:
                logger.exception("cannot watch the new configuration; rolling back")
                self._config, self._projects, self._thresholds = previous
                self._start()  # if even this fails the service stops: let it raise
                return ReloadResult(False, f"cannot apply the configuration: {exc}")
        with self._retry_lock:
            for name in removed:
                self._retry_due.pop(name, None)
        return ReloadResult(
            True, _describe_reload(added, removed, changed), added, removed, changed
        )

    def _scan_pending(self, watched: list[str]) -> None:
        """Queue projects that already have work waiting (restart recovery)."""
        detector = self._detector
        assert detector is not None
        for name in watched:
            project = self._projects[name]
            try:
                snapshot = analyze_repository(project.path)
            except GitError as exc:
                logger.error("startup scan of %s failed: %s", name, exc)
                continue
            unpublished = self._config.effective_auto_push(project) and bool(
                snapshot.branch.ahead
            )
            if snapshot.files or unpublished:
                logger.info("project %s has pending work; queued", name)
                detector.record_activity(name)

    def _generator_for(self, root: Path) -> RuleBasedGenerator:
        """A message generator that knows the architecture of the repository."""
        project = next(
            (p for p in self._projects.values() if _same_repo(p.path, root)), None
        )
        modules = project.modules if project else {}
        return RuleBasedGenerator(profile=detect_profile(root, modules))

    def _project_for(self, root: Path) -> ProjectConfig | None:
        return next(
            (p for p in self._projects.values() if _same_repo(p.path, root)), None
        )

    def _is_protected(self, root: Path, branch: str) -> bool:
        project = self._project_for(root)
        if project is None:  # not one of ours: be conservative
            patterns = self._config.protected_branches
        else:
            patterns = self._config.effective_protected_branches(project)
        return any(fnmatchcase(branch, pattern) for pattern in patterns)

    def _secret_allow_for(self, root: Path) -> list[str]:
        project = self._project_for(root)
        return list(project.secret_scan_allow) if project else []

    def _max_files_for(self, root: Path) -> int:
        project = self._project_for(root)
        if project is None:
            return self._config.max_files_per_commit
        return self._config.effective_max_files(project)

    def _hold_for(self, root: Path) -> bool:
        project = self._project_for(root)
        if project is None:  # not one of ours: never commit unasked
            return True
        return self._config.effective_require_approval(project)

    def _grouper_for(self, root: Path) -> Grouper | None:
        project = self._project_for(root)
        if project is None or not self._config.effective_split_commits(project):
            return None
        profile = detect_profile(root, project.modules)
        return lambda paths: group_paths(paths, profile.module_for)

    # -- one cycle -----------------------------------------------------------------
    def process(self, name: str) -> CycleReport:
        """Run the commit (and, if enabled, push) cycle for one project."""
        project = self._projects[name]
        commits = self._commit_engine.run_all(project.path)
        self._recorder.record_held(name, commits)
        for item in commits:
            if item.outcome is Outcome.HELD:
                continue  # recorded above, once per proposal
            if item.outcome is not Outcome.NOTHING_TO_COMMIT:  # quiet is not news
                self._recorder.record_commit(name, item)
            elif item.reason is Reason.NO_CHANGES:
                self._recorder.record_clean(item.repo)
        commit = commits[-1]

        push = self._publish(name, project)
        logger.info(
            "cycle %s: commit=%s push=%s",
            name,
            ",".join(c.outcome.value for c in commits),
            push.outcome.value if push else "disabled",
        )
        return CycleReport(name, commit, push, tuple(commits))

    def _publish(
        self, name: str, project: ProjectConfig, *, plan_retry: bool = True
    ) -> PushResult | None:
        """Push if ``auto_push`` is on for the project; record the outcome."""
        if not self._config.effective_auto_push(project):
            return None
        push = self._push_engine.run(project.path)
        if push.outcome is not PushOutcome.NOTHING_TO_PUSH:
            self._recorder.record_push(name, push)
        if plan_retry:
            self._plan_retry(name, push, attempt=0)
        return push

    # -- approvals ---------------------------------------------------------------
    def approve(self, pending_id: int) -> tuple[CommitResult, PushResult | None]:
        """Commit a held proposal if nothing changed since it was prepared.

        Raises :class:`ServiceError` for an unknown or already closed proposal.
        A proposal whose files or branch changed is closed as stale and nothing
        is committed; one blocked for another reason stays open.
        """
        record = self._store.get_pending(pending_id)
        if record is None:
            raise ServiceError(f"no held commit #{pending_id}")
        if record.status != "pending":
            raise ServiceError(f"commit #{pending_id} was already {record.status}")
        project = self._projects.get(record.project)
        if project is None:
            raise ServiceError(
                f"project {record.project!r} is not enabled in the configuration"
            )
        message = CommitMessage(
            type=CommitType(record.type),
            subject=record.subject,
            scope=record.scope,
            body=record.body,
            confidence=Confidence(record.confidence),
        )
        result = self._commit_engine.approve(
            Path(record.repo),
            record.files,
            Approval(record.content_digest, record.branch, message),
        )
        if result.outcome is not Outcome.NOTHING_TO_COMMIT:
            self._recorder.record_commit(record.project, result)
        if result.committed:
            self._store.decide_pending(pending_id, "approved", commit_oid=result.commit)
            return result, self._publish(record.project, project, plan_retry=False)
        gone = result.outcome is Outcome.NOTHING_TO_COMMIT
        if gone or result.reason is Reason.CONCURRENT_CHANGE:
            self._store.decide_pending(
                pending_id, "stale", note=result.detail or "the changes are gone"
            )
        return result, None

    # -- push retries -------------------------------------------------------
    def _plan_retry(self, name: str, push: PushResult, attempt: int) -> None:
        """Schedule another push attempt after a transient failure, else clear."""
        transient = push.reason in TRANSIENT_PUSH_REASONS
        with self._retry_lock:
            if not transient or attempt >= len(self._retry_delays):
                if transient:
                    logger.warning(
                        "giving up retrying the push of %s; the next cycle or "
                        "restart will try again",
                        name,
                    )
                self._retry_due.pop(name, None)
                return
            delay = self._retry_delays[attempt]
            self._retry_due[name] = (time.monotonic() + delay, attempt + 1)
        logger.info("push of %s failed (%s); retrying in %ds", name, push.reason, delay)

    def _start_due_retries(self) -> None:
        now = time.monotonic()
        with self._retry_lock:
            due = [
                (n, a)
                for n, (when, a) in self._retry_due.items()
                if when <= now and n not in self._retry_running
            ]
            for name, _ in due:
                self._retry_running.add(name)
            self._retry_threads = [t for t in self._retry_threads if t.is_alive()]
        for name, attempt in due:
            thread = threading.Thread(
                target=self._retry_push,
                args=(name, attempt),
                name=f"gitgatekeeper-push-retry-{name}",
                daemon=True,
            )
            with self._retry_lock:
                self._retry_threads.append(thread)
            thread.start()

    def _retry_push(self, name: str, attempt: int) -> None:
        try:
            project = self._projects[name]
            if not self._config.effective_auto_push(project):
                with self._retry_lock:
                    self._retry_due.pop(name, None)
                return
            result = self._push_engine.run(project.path)
            if result.outcome is not PushOutcome.NOTHING_TO_PUSH:
                self._recorder.record_push(name, result)
            self._plan_retry(name, result, attempt=attempt)
        except Exception:
            logger.exception("push retry for %s crashed", name)
            with self._retry_lock:
                self._retry_due.pop(name, None)
        finally:
            with self._retry_lock:
                self._retry_running.discard(name)

    # -- end-of-day commit --------------------------------------------------------
    def daily_commit_due(self, now: datetime) -> bool:
        """True once per local day, from ``daily_commit_time`` onwards."""
        if not any(
            self._config.effective_daily_commit(p) for p in self._projects.values()
        ):
            return False
        if self._daily_done == now.date():
            return False
        hour, minute = map(int, self._config.daily_commit_time.split(":"))
        return now.time() >= clock_time(hour, minute)

    def _start_daily_commit(self) -> None:
        now = self._clock()
        thread = self._daily_thread
        if (thread is not None and thread.is_alive()) or not self.daily_commit_due(now):
            return
        self._daily_done = now.date()
        thread = threading.Thread(
            target=self._daily_guarded,
            args=(now,),
            name="gitgatekeeper-daily-commit",
            daemon=True,
        )
        self._daily_thread = thread
        thread.start()

    def _daily_guarded(self, now: datetime) -> None:
        try:
            self.run_daily_commit(now)
        except Exception:
            logger.exception("the end-of-day commit crashed")

    def run_daily_commit(self, now: datetime) -> list[str]:
        """Commit the projects worked on today that got no commit today.

        Goes through the normal cycle, so protected branches, the file limit,
        the secret scan and ``auto_push`` apply exactly as always. Returns the
        names of the projects it ran a cycle for.
        """
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        ran: list[str] = []
        for name, project in self._projects.items():
            if self._stop.is_set():
                break
            try:
                if not self._daily_candidate(name, project, day_start):
                    continue
                logger.info("end-of-day commit: running the cycle for %s", name)
                self.process(name)
                ran.append(name)
            except Exception:
                logger.exception("end-of-day commit for %s failed", name)
        return ran

    def _daily_candidate(
        self, name: str, project: ProjectConfig, day_start: datetime
    ) -> bool:
        if not self._config.effective_daily_commit(project):
            return False
        if self._store.has_commit_since(name, day_start):
            return False  # already has a commit today
        try:
            snapshot = analyze_repository(project.path)
        except GitError as exc:
            logger.error("end-of-day scan of %s failed: %s", name, exc)
            return False
        if not snapshot.files:
            return False
        if self._is_protected(project.path, snapshot.branch.name):
            logger.info("end-of-day: %s is on a protected branch; skipped", name)
            return False
        return self._touched.get(name) == day_start.date() or _modified_since(
            project.path, snapshot.files, day_start
        )

    # -- status file (read by `gitgatekeeper status`) ---
    def _write_status(self) -> None:
        detector, monitor = self._detector, self._monitor
        if detector is None or monitor is None or self._started_at is None:
            return
        snapshots = {s.project: s for s in detector.snapshot()}
        errors = monitor.errors
        watched = set(monitor.watched_projects)
        projects = []
        for name, project in self._projects.items():
            snap = snapshots.get(name)
            projects.append(
                {
                    "name": name,
                    "watching": name in watched,
                    "error": errors.get(name),
                    "state": snap.state.value if snap else "idle",
                    "idle_seconds": snap.idle_seconds if snap else None,
                    "remaining_seconds": snap.remaining_seconds if snap else None,
                    "threshold_seconds": snap.threshold_seconds if snap else None,
                    "auto_push": self._config.effective_auto_push(project),
                }
            )
        payload = {
            "reload_supported": True,
            "reload": self._last_reload,
            "pid": os.getpid(),
            "started_at": self._started_at.isoformat(timespec="seconds"),
            "updated_at": time.time(),
            "interval": self._status_interval,
            "projects": projects,
        }
        path = status_path(self._state_dir)
        tmp = path.with_suffix(".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            os.replace(tmp, path)
        except OSError:
            logger.exception("could not write the status file")


def read_status(state_dir: Path) -> dict[str, object] | None:
    """The running service's last status snapshot, or ``None`` if unreadable."""
    try:
        data = json.loads(status_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
