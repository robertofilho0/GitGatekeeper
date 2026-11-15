# GitPilot

GitPilot is a local Git automation agent. It watches your repositories, waits
until you stop working on one, and then commits the changes with a
[Conventional Commit](https://www.conventionalcommits.org/) message. Pushing is
optional and **off by default**.

It is built to be boring and safe: it never rewrites history, never forces
anything, never touches what you staged yourself, and when it is not sure what
belongs in a commit, it does nothing and writes down why.

> Status: alpha (`0.1.0`). Linux only (developed and tested on Ubuntu 24.04).

## Contents

- [How it works](#how-it-works)
- [Architecture](#architecture)
- [Installation](#installation)
- [Configuration](#configuration)
- [Command line](#command-line)
- [Running on Ubuntu](#running-on-ubuntu)
- [Running as a systemd user service](#running-as-a-systemd-user-service)
- [Security model](#security-model)
- [Commit messages](#commit-messages)
- [Data and logs](#data-and-logs)
- [Tests](#tests)
- [Known limitations](#known-limitations)
- [Roadmap](#roadmap)
- [Contributing](#contributing)
- [License](#license)

## How it works

```
file change -> monitor -> inactivity detector --(quiet for N minutes)--> cycle

cycle:  commit engine -> [push engine, only if auto_push] -> history (SQLite)
```

1. A file watcher (Watchdog) reports changes per project, ignoring `.git/` and
   anything Git ignores.
2. Each project has its own inactivity timer (default 10 minutes). Every new
   change restarts it.
3. When a project has been quiet long enough, GitPilot inspects it with the Git
   CLI, selects the files it may commit, builds a message with deterministic
   rules, and commits only those files.
4. If `auto_push` is enabled for that project, it pushes the current branch to
   its configured upstream.
5. Every outcome is recorded in a local SQLite database.

On start, GitPilot also scans each project: work left over from before a restart
(uncommitted changes, or with `auto_push` unpublished commits) is queued again.

## Architecture

```
src/gitpilot/
  config/         Pydantic models and YAML loading/saving
  core/
    project_manager.py  add / remove / enable / disable projects
    monitor.py          Watchdog-based repository monitor (debounced)
    inactivity.py       per-project inactivity timers
    detector.py         runs a callback when a project becomes eligible
    commit_engine.py    safe selection, secret scan, commit, rollback
    push_engine.py      safe push of the current branch
    locking.py          per-repository file locks
    instance.py         single running instance, safe stop
    service.py          the orchestrator behind `gitpilot start`
  git/            Git CLI wrapper, status parser, analyzer, diff reader,
                  sensitive-file and secret detection
  intelligence/   commit message generation (rules; interface for an LLM)
  storage/        SQLite database, history store, recorder
  cli/            Typer commands
  logging_setup.py  JSON-lines logging with credential masking
```

Design choices worth knowing:

- **Git CLI, not a Git library.** Behaviour matches what you get in a terminal,
  including your hooks and configuration. Every call has a timeout, never uses
  a shell, and a timed-out process group is killed as a whole.
- **Deterministic messages.** Messages come from rules, so the same change always
  yields the same message. `intelligence/provider.py` defines the interface a
  future LLM-backed generator would implement.
- **History is best effort and fails safe.** If the database cannot be written,
  GitPilot never assumes a commit is its own and never skips a duplicate check
  in a way that could publish something it should not.

## Installation

Requirements: Linux, Python 3.12+, Git.

```bash
git clone git@github.com:robertofilho0/GitPilot.git
cd GitPilot
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
gitpilot --help
```

## Configuration

GitPilot reads one YAML file. It is found in this order:

1. `--config <path>` on the command line
2. `$GITPILOT_CONFIG`
3. `./config/projects.yaml`
4. `~/.config/gitpilot/projects.yaml`

See [`config/projects.example.yaml`](config/projects.example.yaml):

```yaml
inactivity_minutes: 10   # global default
auto_push: false         # global default
projects:
  - name: my-project
    path: /home/you/projects/my-project
    enabled: true
  - name: notes
    path: /home/you/notes
    inactivity_minutes: 30   # per-project override
    auto_push: true
```

You rarely need to edit it by hand: `gitpilot add <path>` registers a repository.
Keep your real `config/projects.yaml` out of version control.

The configuration is read once when the service starts. After changing it,
restart GitPilot.

State (database, logs, locks, pid file) lives in `$GITPILOT_STATE_DIR`, else
`$XDG_STATE_HOME/gitpilot`, else `~/.local/state/gitpilot`. Every command that
needs it also accepts `--state-dir`.

## Command line

| Command | What it does |
| --- | --- |
| `gitpilot version` | Print the version. |
| `gitpilot projects` | List registered projects and whether each path is a valid repository. |
| `gitpilot add <path> [--name N]` | Register the repository that contains `<path>`. |
| `gitpilot remove <name>` | Unregister a project. The repository is never touched. |
| `gitpilot enable <name>` | Turn monitoring of a project on. |
| `gitpilot disable <name>` | Turn monitoring of a project off. |
| `gitpilot start` | Run in the foreground until Ctrl+C or `gitpilot stop`. |
| `gitpilot stop` | Ask the running instance to stop (SIGTERM only, never SIGKILL). |
| `gitpilot status` | Whether it is running, and per project: state, idle time, time to next cycle, pending files, last commit. |
| `gitpilot history [-p NAME] [-n N] [--files]` | Commits GitPilot made, and whether each was pushed. |
| `gitpilot logs [-p NAME] [--kind commit\|push] [-n N] [--raw]` | Recent cycle events; `--raw` tails the JSON log file. |

`start` runs in the foreground on purpose. To keep it running in the background
use a supervisor such as systemd (below). Only one instance can run per state
directory.

## Running on Ubuntu

```bash
cd ~/Agents/GitPilot
source .venv/bin/activate

gitpilot add ~/projects/my-project
gitpilot projects
gitpilot start          # leave it running in a terminal
```

In another terminal:

```bash
gitpilot status
gitpilot history
gitpilot stop
```

Try it on a throwaway repository first.

## Running as a systemd user service

GitPilot ships a unit template, [`deploy/systemd/gitpilot.service`](deploy/systemd/gitpilot.service).
**Nothing installs it automatically**, and it does not change any system-wide
setting. To use it, copy it to your own user unit directory:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/gitpilot.service ~/.config/systemd/user/gitpilot.service
$EDITOR ~/.config/systemd/user/gitpilot.service   # check the two paths

systemctl --user daemon-reload
systemctl --user enable --now gitpilot.service
systemctl --user status gitpilot.service
```

To stop and remove it:

```bash
systemctl --user disable --now gitpilot.service
rm ~/.config/systemd/user/gitpilot.service
systemctl --user daemon-reload
```

Notes:

- By default a user service runs only while you are logged in. To keep it running
  without a login session, run `loginctl enable-linger $USER` yourself; GitPilot
  never does that.
- GitPilot writes its own JSON log (`gitpilot logs --raw`), so `journalctl
  --user -u gitpilot` shows little more than start and stop.
- Pushing over SSH needs a key GitPilot can use without a prompt. GitPilot never
  asks for passwords and never changes your authentication setup. Either use a
  key without a passphrase for that remote, or uncomment the `SSH_AUTH_SOCK`
  line in the unit that matches your desktop's SSH agent.
- On stop, systemd sends SIGTERM and waits up to 60 seconds before escalating, so
  a commit in progress can finish.

## Security model

These rules are enforced in code and covered by tests. They are not settings.

**Git operations**

- Never runs `git reset --hard`, `git clean` or `git push --force` (no `+` in
  the push refspec either), and never overwrites existing changes.
- Never runs a commit during a merge, rebase, cherry-pick, revert or bisect, on
  a detached HEAD, with conflicts, or while an `index.lock` exists.
- Never creates empty commits.
- Verifies repository state before and after every Git operation. If the state
  changed underneath it, it rolls back its own staging and stops.
- Respects `.gitignore`.

**Your work stays yours**

- Files you staged yourself (including partially staged files) are never added
  to a GitPilot commit, and stay staged afterwards.
- GitPilot commits only paths it selected, using literal pathspecs, so unusual
  file names cannot widen a commit.
- It does not assume every change in a repository belongs to it. When it cannot
  separate its changes safely, it skips the cycle and records the reason.

**Secrets**

- Files that commonly hold secrets (`.env`, private keys, tokens, credentials,
  cloud and SSH config...) are never selected.
- Added lines are scanned for credential patterns. A match aborts the whole
  cycle and the finding is recorded, without its value.
- Content that cannot be verified (too large, unreadable) is not committed.

**Push**

- Off by default (`auto_push: false`); enabled per project or globally.
- Pushes only the current branch to its already configured upstream. It never
  creates an upstream, and skips when there is none or when the branch is behind.
- Pushes only commits GitPilot itself recorded. Your own unpublished commits are
  never published by it.
- Never changes your Git or SSH authentication configuration and never prompts.
  If a push fails, the local commit is kept.
- Credentials embedded in URLs are masked in logs and errors.

**Process**

- No `shell=True`; every external process has a timeout.
- One lock per repository; a separate lock for push.
- Duplicate-commit protection through a content fingerprint.
- Single instance per state directory; `stop` signals only a process that holds
  the instance lock and looks like GitPilot.
- State, log and database files are private (`0600`, directories `0700`).

## Commit messages

Messages follow Conventional Commits: `type(scope): subject`. The type
(`feat`, `fix`, `docs`, `test`, `refactor`, `style`, `build`, `ci`, `chore`...)
and scope come from the paths and the nature of the change, and a confidence
level is stored with each commit. When nothing specific can be said, the message
is deliberately generic rather than invented.

## Data and logs

- `gitpilot.db`: SQLite (WAL). Tables `commits` and `events`; old events are
  pruned automatically.
- `logs/gitpilot.log`: JSON lines, rotated (5 MB x 3).
- `status.json`: live snapshot used by `gitpilot status`; removed on stop.
- `locks/`, `gitpilot.pid`: coordination files.

## Tests

```bash
source .venv/bin/activate
ruff check .
ruff format --check .
pytest -q
pytest --cov=gitpilot --cov-report=term-missing   # coverage
```

Tests use temporary directories and isolated repositories with a hermetic Git
environment. They never touch your real repositories or your GitPilot state.

## Known limitations

- A push that failed is retried at the next cycle (or the next start with
  `auto_push` on), not on a timer.
- Configuration changes require a restart.
- If the process dies between creating a commit and recording it, that commit is
  left unrecorded. GitPilot will never push such a commit.
- Idle time and countdowns in `gitpilot status` exist only while the service runs.
- Linux only.

## Roadmap

- LLM-backed commit message provider (opt-in, behind the existing interface).
- Reload configuration without restarting.
- A command to preview what the next commit of a project would contain.
- Retry policy for failed pushes.
- Desktop notifications.

## Contributing

1. Fork and create a branch.
2. Set up the environment as in [Installation](#installation).
3. Add tests with your change. Anything that touches Git must be tested on a
   temporary repository.
4. Run `ruff check .`, `ruff format --check .` and `pytest -q`; all must pass.
5. Use Conventional Commit messages and open a pull request.

Changes that weaken a rule in the [Security model](#security-model) will not be
accepted without a very good reason and a test proving the new behaviour is safe.

## License

[MIT](LICENSE).
