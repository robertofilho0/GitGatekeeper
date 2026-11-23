from __future__ import annotations

import pytest

from gitgatekeeper.git import is_sensitive_path
from gitgatekeeper.git.sensitive import is_lockfile


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "config/.env",
        ".env.local",
        ".env.production",
        "prod.env",
        ".ENV",
        "keys/server.pem",
        "id_rsa",
        "home/.ssh/config",
        "home/.ssh/known_hosts",
        ".aws/credentials",
        "id_ed25519",
        "cert.p12",
        "store.jks",
        "credentials.json",
        "secrets.yaml",
        "service-account-prod.json",
        "client_secret_123.json",
        ".npmrc",
        ".pypirc",
        ".netrc",
        "terraform.tfstate",
        "prod.tfvars",
        "deploy/private.key",
        "src/database/database.sqlite",
        "data/app.db",
        "data/app.sqlite3",
        "data/app.db-wal",
        "DATA/APP.DB",
    ],
)
def test_sensitive(path: str) -> None:
    assert is_sensitive_path(path)


@pytest.mark.parametrize(
    "path",
    [
        ".env.example",
        ".env.sample",
        ".env.template",
        "src/app.py",
        "README.md",
        "id_rsa.pub",
        "docs/environment.md",
        "src/env.py",
        "monkey.txt",
        "keyboard.py",
        "package.json",
        "",
    ],
)
def test_not_sensitive(path: str) -> None:
    assert not is_sensitive_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "package-lock.json",
        "web/yarn.lock",
        "api/composer.lock",
        "Cargo.lock",
        "a/GO.SUM",
    ],
)
def test_lockfiles_are_recognized(path: str) -> None:
    assert is_lockfile(path)


@pytest.mark.parametrize(
    "path", ["package.json", "lock.py", "data.json", "composer.json"]
)
def test_other_files_are_not_lockfiles(path: str) -> None:
    assert not is_lockfile(path)
