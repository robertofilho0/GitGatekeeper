"""Name-based detection of files that commonly hold secrets.

This looks at paths only. It is deliberately conservative: when a name is
ambiguous (a ``.pem`` can be a public certificate) it is treated as sensitive,
because wrongly skipping a file is cheap and wrongly committing a key is not.
"""

from __future__ import annotations

from pathlib import PurePosixPath

_EXACT_NAMES = frozenset(
    {
        ".netrc",
        "_netrc",
        ".git-credentials",
        ".pypirc",
        ".npmrc",
        ".htpasswd",
        ".pgpass",
        "credentials",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "secrets.toml",
        "secret.json",
        "secret.yaml",
        "secret.yml",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "kubeconfig",
        "terraform.tfstate",
        "terraform.tfstate.backup",
    }
)
_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".ppk",
    ".kdbx",
    ".tfvars",
    # local databases: they change on every run and may hold real data
    ".sqlite",
    ".sqlite3",
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite-journal",
)
_PREFIXES = ("service-account", "serviceaccount", "client_secret")
_SENSITIVE_DIRS = frozenset({".ssh", ".aws", ".gnupg"})
_ENV_TEMPLATES = frozenset(
    {".env.example", ".env.sample", ".env.template", ".env.dist", ".env.defaults"}
)


def is_sensitive_path(path: str) -> bool:
    """True if ``path`` (POSIX, relative or absolute) looks like a secrets file."""
    pure = PurePosixPath(path)
    name = pure.name.lower()
    if not name:
        return False
    if name in _ENV_TEMPLATES:
        return False
    if name == ".env" or name.startswith(".env.") or name.endswith(".env"):
        return True
    if name in _EXACT_NAMES or name.endswith(_SUFFIXES):
        return True
    if name.startswith(_PREFIXES) and name.endswith(".json"):
        return True
    return any(part.lower() in _SENSITIVE_DIRS for part in pure.parts[:-1])
