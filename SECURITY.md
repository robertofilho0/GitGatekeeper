# Security policy

GitGatekeeper reads and commits inside your repositories, so a flaw in it can
matter more than in most tools. Please report problems privately.

## Reporting a vulnerability

Use GitHub's private reporting: open the **Security** tab of the repository,
choose **Report a vulnerability** and describe the problem. Please do not open a
public issue for it.

Include, if you can: the GitGatekeeper version (`gitgatekeeper version`), your
Git version and operating system, the configuration involved (remove anything
private) and the smallest steps that reproduce it.

This is a project maintained by one person in their spare time. Reports are read
and answered on a best-effort basis, with no guaranteed response time.

## What counts as a security problem

The promises in the [Security model](README.md#security-model) are the scope.
Anything that breaks one of them is a vulnerability, for example:

- a commit or push on a protected branch, or to anything other than the
  upstream of the current branch;
- a force-push, merge, pull, `reset --hard`, or any other command that can lose
  work, being run;
- a secret from a changed file being committed or pushed despite the scan, or
  written to a log, the history database or the terminal;
- credentials in a remote URL appearing unmasked anywhere;
- the program contacting a host other than the remote of a repository it is
  asked to push to or check;
- a path or file name leading GitGatekeeper to read, write or commit outside the
  repository it is working on.

False negatives of the secret scan for an unusual token format are welcome as
ordinary issues (with a made-up example, never a real secret).

## Supported versions

Only the latest release, and the `main` branch, receive fixes.
