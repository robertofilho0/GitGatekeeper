# Changelog

All notable changes are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.1.1] - not yet released

First version published on PyPI (`pipx install gitgatekeeper`).

### Changed

- Releases are uploaded to PyPI by a workflow that uses Trusted Publishing, with
  no token or secret, after the maintainer approves it.
- The README links to files with absolute addresses, so they work on PyPI too.

### Fixed

- A timing-dependent test could fail on a slow machine.

## [0.1.0] - 2026-12-01

First public version. Formerly developed under the name GitPilot.

### Added

- A service that watches your repositories, waits for inactivity and commits
  with specific Conventional Commit messages written by rules, entirely locally.
- One cycle can be split into several commits by module, with a file limit.
- Safety model: protected branches (never committed or pushed), secret scan,
  conflict-marker guard, no force-push, merge or pull, push only to the upstream.
- Optional push of what it committed, with retries after network failures.
- A daily commit at a fixed time.
- Approval queue: `pending`, `approve`, `reject` for projects that require it.
- `reload` applies a changed configuration without a restart.
- `init` finds repositories and registers the ones you pick.
- `service install | uninstall | status` runs it as a systemd user service.
- `undo` takes back the last commit of a project, keeping every file.
- `migrate` copies settings and history from the old GitPilot name.
- `check`, `profile`, `status`, `history`, `logs` for inspection.
- CI on Python 3.12 and 3.13, with a package build checked by `twine`.
