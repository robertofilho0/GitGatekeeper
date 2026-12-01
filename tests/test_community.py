"""The files that make the repository usable as an open source project."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
GITHUB = ROOT / ".github"
DOCS = (
    "README.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CODE_OF_CONDUCT.md",
    "CHANGELOG.md",
)

pytestmark = pytest.mark.skipif(
    not (ROOT / "pyproject.toml").is_file(), reason="not running from a source checkout"
)


def read(path: str | Path) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", [*DOCS, "LICENSE", ".github/PULL_REQUEST_TEMPLATE.md"])
def test_the_community_files_exist_and_are_not_empty(name: str) -> None:
    assert len(read(name).strip()) > 100


def _slug(heading: str) -> str:
    text = re.sub(r"[^\w\s-]", "", heading.lower())
    return re.sub(r"\s", "-", text.strip())


def _anchors(text: str) -> set[str]:
    return {_slug(m.group(1)) for m in re.finditer(r"^#{1,6}\s+(.*)$", text, re.M)}


@pytest.mark.parametrize("name", DOCS)
def test_relative_links_and_anchors_resolve(name: str) -> None:
    text = read(name)
    for target in re.findall(r"\]\((?!https?:|mailto:)([^)\s]+)\)", text):
        file_part, _, anchor = target.partition("#")
        path = ROOT / file_part if file_part else ROOT / name
        assert path.exists(), f"{name}: {target}"
        if anchor and path.suffix == ".md":
            assert anchor in _anchors(path.read_text(encoding="utf-8")), (
                f"{name}: {target}"
            )


def test_security_policy_gives_a_private_route_and_a_scope() -> None:
    text = read("SECURITY.md")
    assert "Report a vulnerability" in text
    assert "public issue" in text
    assert "(README.md#security-model)" in text
    assert "latest release" in text


def test_contributing_states_the_rules_and_the_checks() -> None:
    text = read("CONTRIBUTING.md")
    for needle in (
        "Local only",
        "Never lose work",
        "ruff check .",
        "ruff format --check .",
        "pytest -q",
        "pip install -e",
        "Conventional Commits",
        "SECURITY.md",
        "CODE_OF_CONDUCT.md",
    ):
        assert needle in text, needle
    assert "--hard" in text  # says what is never run


def test_readme_points_to_the_community_files() -> None:
    text = read("README.md")
    for target in ("CONTRIBUTING.md", "SECURITY.md", "CODE_OF_CONDUCT.md"):
        assert f"/blob/main/{target})" in text


def test_issue_forms_are_valid_and_collect_what_a_maintainer_needs() -> None:
    for name, must in (
        ("bug_report.yml", {"what", "steps", "version", "environment"}),
        ("feature_request.yml", {"problem", "idea", "safety"}),
    ):
        form = yaml.safe_load((GITHUB / "ISSUE_TEMPLATE" / name).read_text("utf-8"))
        assert form["name"] and form["description"]
        ids = {item["id"] for item in form["body"] if "id" in item}
        assert must <= ids
        required = {
            item["id"]
            for item in form["body"]
            if item.get("validations", {}).get("required")
        }
        assert must <= required


def test_issue_chooser_blocks_blank_issues_and_routes_security_privately() -> None:
    chooser = yaml.safe_load(
        (GITHUB / "ISSUE_TEMPLATE" / "config.yml").read_text("utf-8")
    )
    assert chooser["blank_issues_enabled"] is False
    (link,) = chooser["contact_links"]
    assert link["url"].endswith("/security/advisories/new")
    assert "robertofilho0/GitGatekeeper" in link["url"]


def test_pull_request_template_asks_for_the_checks() -> None:
    text = read(".github/PULL_REQUEST_TEMPLATE.md")
    for needle in ("ruff check .", "pytest -q", "CHANGELOG.md", "Security model"):
        assert needle in text


def test_changelog_has_an_unreleased_section_and_the_current_version() -> None:
    text = read("CHANGELOG.md")
    version = tomllib.loads(read("pyproject.toml"))["project"]["version"]
    assert "## [Unreleased]" in text
    assert f"## [{version}]" in text
    assert text.index("[Unreleased]") < text.index(f"[{version}]")


def test_package_metadata_names_an_author_and_the_sdist_ships_the_docs() -> None:
    project = tomllib.loads(read("pyproject.toml"))["project"]
    assert project["authors"] and project["authors"][0]["name"]
    manifest = read("MANIFEST.in")
    for name in (
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "CODE_OF_CONDUCT.md",
    ):
        assert name in manifest


def _shipped_text_files() -> list[Path]:
    """Files that are published, not caches or local tool state."""
    files = [
        ROOT / name for name in (*DOCS, "LICENSE", "pyproject.toml", "MANIFEST.in")
    ]
    for folder, pattern in (
        (".github", "*"),
        ("config", "*"),
        ("deploy", "*"),
        ("src", "*.py"),
    ):
        files += [
            path
            for path in (ROOT / folder).rglob(pattern)
            if path.is_file() and "__pycache__" not in path.parts
        ]
    return files


def test_no_personal_details_in_the_shipped_text_files() -> None:
    forbidden = ("robertodev", "/home/robert", "ideapad")
    files = _shipped_text_files()
    assert len(files) > 50  # the list really covers the sources
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore").lower()
        for word in forbidden:
            assert word not in text, f"{path.relative_to(ROOT)} mentions {word!r}"
