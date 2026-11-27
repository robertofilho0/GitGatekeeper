# Contributing to GitGatekeeper

Thanks for helping. This is a small project with a few firm rules, because the
tool works inside people's repositories.

## Principles that do not bend

1. **Local only.** No telemetry, no network calls, no cloud service. The only
   things that may talk to a remote are the push engine (`git push`) and
   `gitgatekeeper check` (`git ls-remote`, read-only). A test enforces this.
2. **Never lose work.** No force-push, merge, pull, `reset --hard`, `clean` or
   checkout over modified files. `undo` uses `reset --mixed` and only for a
   commit that was never pushed.
3. **Protected branches stay untouched**, and a push goes only to the upstream of
   the current branch.
4. **Nothing sensitive leaks:** secrets are scanned before committing, and
   credentials are masked wherever they could be printed.
5. **Few dependencies.** Runtime dependencies are `watchdog`, `pydantic`, `pyyaml`,
   `typer` and `rich`; adding one needs a strong reason.

A change that weakens any of these will not be accepted without a test proving
the new behaviour is safe.

## Setting up

```bash
git clone https://github.com/robertofilho0/GitGatekeeper.git
cd GitGatekeeper
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Python 3.12 or newer. Linux is the supported platform for now.

## Before you open a pull request

```bash
ruff check .
ruff format --check .      # `ruff format .` fixes it
pytest -q
```

All three must pass; CI runs them on Python 3.12 and 3.13.

- **Add tests with your change.** Anything that touches Git must run on a
  temporary repository (see `tests/conftest.py`); tests never touch your real
  repositories or state.
- A new safety rule should come with a test that fails without it.
- Document user-visible changes in the README, and add a line to
  [CHANGELOG.md](CHANGELOG.md) under *Unreleased*.
- Use [Conventional Commits](https://www.conventionalcommits.org/) for messages
  (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `build:`).
- Keep pull requests focused: one idea per PR is easier to review and to revert.

## Reporting bugs and asking for features

Use the issue templates. For anything security related, follow
[SECURITY.md](SECURITY.md) instead of opening a public issue.

## Code of conduct

Everyone taking part is expected to follow the
[Code of Conduct](CODE_OF_CONDUCT.md).
