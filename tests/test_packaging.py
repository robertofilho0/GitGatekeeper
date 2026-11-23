"""Package metadata and the CI workflows stay consistent with each other."""

from __future__ import annotations

import re
import tomllib
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from pathlib import Path

import pytest
import yaml

import gitgatekeeper

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
WORKFLOWS = ROOT / ".github" / "workflows"

pytestmark = pytest.mark.skipif(
    not PYPROJECT.is_file(), reason="not running from a source checkout"
)


def _project() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]


def test_license_is_an_spdx_expression_not_the_deprecated_table() -> None:
    project = _project()
    assert project["license"] == "MIT"
    assert project["license-files"] == ["LICENSE"]
    assert (ROOT / "LICENSE").is_file()
    assert not [c for c in project["classifiers"] if c.startswith("License ::")]


def test_build_backend_understands_spdx_licenses() -> None:
    requires = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["build-system"][
        "requires"
    ]
    (setuptools,) = [r for r in requires if r.startswith("setuptools")]
    assert int(re.search(r">=(\d+)", setuptools).group(1)) >= 77


def test_python_versions_match_classifiers_and_ci() -> None:
    project = _project()
    assert project["requires-python"] == ">=3.12"
    tested = {
        c.rsplit(" ", 1)[1]
        for c in project["classifiers"]
        if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c)
    }
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    matrix = set(ci["jobs"]["test"]["strategy"]["matrix"]["python"])
    assert tested == matrix == {"3.12", "3.13"}


def test_installed_version_matches_pyproject() -> None:
    try:
        installed = installed_version("gitgatekeeper")
    except PackageNotFoundError:
        pytest.skip("package is not installed")
    assert gitgatekeeper.__version__ == installed
    assert gitgatekeeper.__version__ == _project()["version"]


def test_entry_point_and_urls() -> None:
    project = _project()
    scripts = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts == {"gitgatekeeper": "gitgatekeeper.cli.main:app"}
    for url in project["urls"].values():
        assert url.startswith("https://github.com/robertofilho0/GitGatekeeper")
    assert "gitpilot" not in PYPROJECT.read_text(encoding="utf-8").lower()


def _steps(workflow: str, job: str) -> str:
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    return "\n".join(
        str(step.get("run", "")) + str(step.get("uses", ""))
        for step in data["jobs"][job]["steps"]
    )


def test_ci_runs_lint_format_and_tests() -> None:
    text = _steps("ci.yml", "test")
    for command in ("ruff check .", "ruff format --check .", "pytest"):
        assert command in text


def test_ci_checks_and_installs_the_built_package() -> None:
    text = _steps("ci.yml", "package")
    for command in ("python -m build", "twine check --strict", "gitgatekeeper version"):
        assert command in text


def test_workflows_have_least_privilege_and_never_publish() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data["permissions"] == {"contents": "read"}, path.name
        text = path.read_text(encoding="utf-8")
        assert "twine upload" not in text
        assert "pypi-publish" not in text
        assert "id-token" not in text
        assert "secrets." not in text


def test_release_workflow_runs_on_version_tags_only() -> None:
    data = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    triggers = data.get("on", data.get(True))
    assert triggers["push"]["tags"] == ["v*"]
    assert "branches" not in triggers["push"]


def test_manifest_ships_what_the_sdist_needs() -> None:
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    for needle in ("LICENSE", "README.md", "config", "deploy", "tests"):
        assert needle in manifest
