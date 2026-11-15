"""Secret detection. Sample credentials are assembled at runtime so that this
file itself never trips a scanner (GitPilot may commit its own repository)."""

from __future__ import annotations

import pytest

from gitpilot.git.secrets import SecretFinding, scan_lines

AWS = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
GITHUB = "gh" + "p_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
SLACK = "xo" + "xb-" + "1234567890-abcdefghij"
GOOGLE = "AI" + "za" + "SyA-1234567890abcdefghijklmnopqrstu"
STRIPE = "sk" + "_live_" + "abcdefghijklmnop1234"
PEM = "-----BEGIN " + "RSA PRIVATE KEY-----"


def rules(*lines: str) -> list[str]:
    return [f.rule for f in scan_lines("f.py", lines)]


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        (PEM, "private-key"),
        ("-----BEGIN " + "OPENSSH PRIVATE KEY-----", "private-key"),
        ("-----BEGIN " + "PRIVATE KEY-----", "private-key"),
        (f"aws = '{AWS}'", "aws-access-key"),
        (f"export GH={GITHUB}", "github-token"),
        ("t = 'github" + "_pat_" + "A" * 30 + "'", "github-token"),
        (f"SLACK={SLACK}", "slack-token"),
        (f"key: {GOOGLE}", "google-api-key"),
        (f"stripe = {STRIPE}", "stripe-key"),
        ("url = 'postgres://admin:s3cretpass@db.internal/app'", "credentials-in-url"),
        ('password = "Tr0ub4dor&3xyz"', "hardcoded-secret"),
        ("API_KEY: 'a1b2c3d4e5f6g7h8'", "hardcoded-secret"),
        ('{"auth_token": "9f8e7d6c5b4a3921"}', "hardcoded-secret"),
        ("DB_PASSWORD='longsecretvaluewithoutdigits'", "hardcoded-secret"),
    ],
)
def test_detected(line: str, rule: str) -> None:
    assert rules(line) == [rule]


@pytest.mark.parametrize(
    "line",
    [
        "password = os.environ['DB_PASSWORD']",
        "password = getpass.getpass()",
        'password = "changeme123"',
        'password = "your-password-here1"',
        'token = "${GITHUB_TOKEN}"',
        'token = "{{ secrets.TOKEN }}"',
        'api_key = "<insert key 12345>"',
        'secret = "xxxxxxxxxxxx"',
        'password = "aaaaaaaaaaaa"',
        'password = "short1"',
        'password = "justwords"',
        "# the password is stored elsewhere",
        "url = 'https://example.com/path'",
        "url = 'https://user@example.com/path'",
        "git@github.com:org/repo.git",
        "AKIAshort",
        "def reset_password(user):",
        "token_count = 1234567890",
        "",
    ],
)
def test_not_flagged(line: str) -> None:
    assert rules(line) == []


def test_one_finding_per_rule_even_with_repeats() -> None:
    assert rules(PEM, PEM, f"a={AWS}", f"b={AWS}") == ["private-key", "aws-access-key"]


def test_finding_carries_path_and_rule_only() -> None:
    (finding,) = scan_lines("src/app.py", [f"k = '{AWS}'"])
    assert finding == SecretFinding("src/app.py", "aws-access-key")
    assert AWS not in repr(finding)


def test_assignment_value_never_in_finding() -> None:
    (finding,) = scan_lines("a.py", ['password = "Tr0ub4dor&3xyz"'])
    assert "Tr0ub4dor" not in repr(finding)


def test_accepts_any_iterable() -> None:
    assert [f.rule for f in scan_lines("a", iter([PEM]))] == ["private-key"]
