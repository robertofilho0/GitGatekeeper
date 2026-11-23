"""Read-only readiness check of a project (``gitgatekeeper check``).

Looks only at the local repository and its configuration; it never contacts a
remote, so it is safe and instant. It answers "will GitGatekeeper be able to commit
and publish here, and if not, what do I run?".
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase

from gitgatekeeper.config import AppConfig, ProjectConfig
from gitgatekeeper.core.push_engine import (
    NO_PROMPT_ENV,
    PushReason,
    classify_failure,
    redact,
)
from gitgatekeeper.git.analyzer import analyze_repository
from gitgatekeeper.git.repository import GitError, find_repository_root, run_git

PROBE_TIMEOUT_SECONDS = 20.0


class Level(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class Check:
    level: Level
    text: str
    fix: str = ""


def _config_value(root, key: str) -> str | None:  # type: ignore[no-untyped-def]
    result = run_git(["config", "--get", key], root)
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _upstream_fix(root, branch: str) -> str:  # type: ignore[no-untyped-def]
    """The command that gives ``branch`` an upstream, naming the right remote."""
    remotes = run_git(["remote"], root).stdout.split()
    if not remotes:
        return (
            "create the repository on your Git host, then run: "
            f"git remote add origin <url> && git push -u origin {branch}"
        )
    name = "origin" if "origin" in remotes else remotes[0]
    return f"git push -u {name} {branch}"


def explain_remote_failure(output: str, remote: str) -> Check:
    """Turn Git's error text from a remote probe into a finding with a fix."""
    text = output.lower()
    reason = classify_failure(output)
    if "host key verification failed" in text:
        return Check(
            Level.FAIL,
            f"the SSH host key of {remote!r} is not trusted yet",
            "run `git ls-remote --heads "
            f"{remote}` once in a terminal and accept the host key only if its "
            "fingerprint matches the one the provider publishes",
        )
    if "permission denied (publickey" in text:
        return Check(
            Level.FAIL,
            f"{remote!r} rejected your SSH key",
            "add the content of ~/.ssh/id_ed25519.pub (the .pub file only) to "
            "your account's SSH keys on that host",
        )
    if reason is PushReason.AUTH_FAILED:
        return Check(
            Level.FAIL,
            f"cannot authenticate to {remote!r} without a prompt "
            "(or the repository was not found)",
            "check the remote URL and your access; GitGatekeeper cannot type "
            "passwords, so use an SSH key or a credential helper",
        )
    if reason is PushReason.NETWORK:
        return Check(
            Level.WARN,
            f"cannot reach {remote!r} right now ({redact(output)[-120:]})",
            "this is only a problem if it persists; failed pushes are retried",
        )
    return Check(Level.WARN, f"could not probe {remote!r}: {redact(output)[-160:]}")


def _probe_remote(root, remote: str, ref: str) -> Check:  # type: ignore[no-untyped-def]
    try:
        result = run_git(
            ["ls-remote", "--heads", remote, ref],
            root,
            timeout=PROBE_TIMEOUT_SECONDS,
            new_session=True,
            extra_env=NO_PROMPT_ENV,
        )
    except GitError as exc:
        return Check(Level.WARN, f"remote {remote!r} did not answer: {exc}")
    if result.returncode == 0:
        return Check(Level.OK, f"remote {remote!r} is reachable and accepts you")
    return explain_remote_failure(result.stderr or result.stdout, remote)


def check_project(
    config: AppConfig, project: ProjectConfig, *, probe_remote: bool = False
) -> list[Check]:
    """Return the findings for ``project``; never raises for Git problems.

    With ``probe_remote`` it also runs one read-only ``git ls-remote`` against
    the upstream's remote (never prompting) to catch access problems early.
    """
    checks: list[Check] = []
    try:
        root = find_repository_root(project.path)
        if root is None:
            return [Check(Level.FAIL, f"{project.path} is not a Git repository")]
        snapshot = analyze_repository(root)
    except (GitError, OSError) as exc:
        return [Check(Level.FAIL, f"cannot inspect the repository: {exc}")]

    for key, label in (("user.name", "name"), ("user.email", "email")):
        if _config_value(root, key) is None:
            checks.append(
                Check(
                    Level.FAIL,
                    f"Git {label} is not configured; commits would fail",
                    f"git config --global {key} 'value'",
                )
            )

    branch = snapshot.branch
    for blocker in snapshot.blockers:
        checks.append(Check(Level.WARN, f"blocked right now: {blocker}"))
    if branch.detached or branch.name is None:
        checks.append(
            Check(Level.FAIL, "HEAD is detached; GitGatekeeper will not commit")
        )
        return checks
    protected = config.effective_protected_branches(project)
    if any(fnmatchcase(branch.name, p) for p in protected):
        checks.append(
            Check(
                Level.WARN,
                f"branch {branch.name!r} is protected; GitGatekeeper will not commit "
                "or push here",
                "work on another branch, or set `protected_branches: []` for "
                "this project",
            )
        )
    else:
        checks.append(Check(Level.OK, f"branch {branch.name!r} is not protected"))

    limit = config.effective_max_files(project)
    pending = len(snapshot.files)
    if pending > limit:
        checks.append(
            Check(
                Level.WARN,
                f"{pending} changed files exceed the limit of {limit} per cycle; "
                "GitGatekeeper will commit nothing here",
                "commit in batches yourself, or raise `max_files_per_commit` "
                "for this project in the config",
            )
        )

    if not config.effective_auto_push(project):
        checks.append(
            Check(
                Level.WARN,
                "auto_push is off; commits stay local",
                "set `auto_push: true` for this project in the config",
            )
        )
        return checks

    remote = _config_value(root, f"branch.{branch.name}.remote")
    merge = _config_value(root, f"branch.{branch.name}.merge")
    if remote is None or merge is None or remote == ".":
        checks.append(
            Check(
                Level.FAIL,
                f"branch {branch.name!r} has no remote upstream; nothing can be pushed",
                _upstream_fix(root, branch.name),
            )
        )
        return checks
    target = merge.removeprefix("refs/heads/")
    if any(fnmatchcase(target, p) for p in protected):
        checks.append(
            Check(
                Level.WARN,
                f"the upstream branch {target!r} is protected; pushes are refused",
            )
        )
    else:
        checks.append(Check(Level.OK, f"pushes go to {remote}/{target}"))
    if probe_remote:
        checks.append(_probe_remote(root, remote, merge))
    if branch.ahead is None:
        checks.append(Check(Level.WARN, "the upstream was never fetched", "git fetch"))
    else:
        if branch.behind:
            checks.append(
                Check(
                    Level.WARN,
                    f"{branch.behind} commit(s) behind upstream; pushes are refused",
                    "git pull --rebase",
                )
            )
        if branch.ahead:
            checks.append(
                Check(Level.OK, f"{branch.ahead} commit(s) waiting to be pushed")
            )
    return checks
