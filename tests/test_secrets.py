"""Secret detection. Sample credentials are assembled at runtime so that this
file itself never trips a scanner (GitGatekeeper may commit its own repository)."""

from __future__ import annotations

import pytest

from gitgatekeeper.git.secrets import SecretFinding, scan_lines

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


def test_findings_say_where_to_look_but_never_what_matched() -> None:
    lines = ["a = 1", "b = 2", f"k = '{AWS}'"]
    (finding,) = scan_lines("src/app.py", lines, numbers=[10, 11, 12])
    assert (finding.path, finding.line, finding.rule) == (
        "src/app.py",
        12,
        "aws-access-key",
    )
    assert finding.describe() == "src/app.py:12 (aws-access-key)"
    assert AWS not in repr(finding) and AWS not in finding.describe()


def test_without_line_numbers_the_finding_still_names_the_file() -> None:
    (finding,) = scan_lines("a.py", [f"k = '{AWS}'"])
    assert finding.line is None and finding.describe() == "a.py (aws-access-key)"


def test_allow_hardcoded_only_relaxes_the_assignment_heuristic() -> None:
    assignment = ['password = "Tr0ub4dor&3xyz"']
    assert [f.rule for f in scan_lines("a", assignment)] == ["hardcoded-secret"]
    assert scan_lines("a", assignment, allow_hardcoded=True) == []
    strong = [f"k = '{AWS}'", 'x = "postgres://user:hunter2pass@db.example/app"']
    rules = {f.rule for f in scan_lines("a", strong, allow_hardcoded=True)}
    assert rules == {"aws-access-key", "credentials-in-url"}


# -- credentials in URLs: examples are not leaks ------------------------------------
def _url_rules(path: str, line: str) -> list[str]:
    return [f.rule for f in scan_lines(path, [line])]


def test_local_example_urls_in_env_templates_are_not_secrets() -> None:
    line = "DATABASE_URL=postgres://app:Xk29fjs82@localhost:5432/app"
    assert _url_rules("backend/.env.example", line) == []
    assert _url_rules(".env.sample", line.replace("localhost", "db")) == []
    assert _url_rules(".env.dist", line.replace("localhost", "127.0.0.1")) == []


def test_the_same_local_url_in_any_other_file_still_counts() -> None:
    line = "DATABASE_URL=postgres://app:Xk29fjs82@localhost:5432/app"
    assert _url_rules("config/app.yml", line) == ["credentials-in-url"]
    assert _url_rules("README.md", line) == ["credentials-in-url"]


def test_a_remote_host_is_a_secret_even_in_an_env_template() -> None:
    line = "DATABASE_URL=postgres://app:Xk29fjs82@db.prod.company.net:5432/app"
    assert _url_rules(".env.example", line) == ["credentials-in-url"]


def test_stock_and_placeholder_passwords_never_count() -> None:
    for line in (
        "postgres://postgres:postgres@db.prod.company.net/app",
        "mysql://user:password@db.company.net/app",
        "redis://default:changeme@cache.company.net:6379",
        "https://deploy:${TOKEN}@git.company.net/repo.git",
        "amqp://guest:<password>@mq.company.net",
    ):
        assert _url_rules("docs/setup.md", line) == [], line


def test_a_real_looking_token_in_a_url_is_found_on_any_line() -> None:
    lines = [
        "postgres://postgres:postgres@localhost/app",
        "https://deploy:ghp_a1b2c3d4e5f6@github.com/me/repo.git",
    ]
    assert [f.rule for f in scan_lines("notes.md", lines, (4, 5))] == [
        "credentials-in-url"
    ]
    assert scan_lines("notes.md", lines, (4, 5))[0].line == 5
