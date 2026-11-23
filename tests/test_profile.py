"""Project profile: modules inferred from the layout, and user overrides."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from gitgatekeeper.config import AppConfig, ProjectConfig, load_config, save_config
from gitgatekeeper.intelligence.profile import (
    ModuleRule,
    ProjectProfile,
    detect_profile,
    module_from_filename,
    slugify,
)

from .conftest import RepoFactory
from .diff_helpers import commit_all, write

PY = ProjectProfile(python_packages=frozenset({"gitgatekeeper"}))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Billing", "billing"),
        ("UserProfile", "user-profile"),
        ("logging_setup", "logging-setup"),
        ("HTTPServer", "httpserver"),
        ("  ", None),
        ("___", None),
        ("ação", "a-o"),
    ],
)
def test_slugify(text: str, expected: str | None) -> None:
    assert slugify(text) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/ActivityService.php", "activity"),
        ("app/Http/Controllers/InvoiceController.php", "invoice"),
        ("src/logging_setup.py", "logging-setup"),
        ("JsonStore.php", "json"),
        ("Exceptions.php", "exceptions"),
        ("index.php", None),
        ("__init__.py", None),
        ("Service.php", "service"),  # nothing left once the role word is removed
    ],
)
def test_module_from_filename(path: str, expected: str | None) -> None:
    assert module_from_filename(path) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/gitgatekeeper/core/service.py", "core"),
        ("src/gitgatekeeper/logging_setup.py", "logging-setup"),
        ("src/gitgatekeeper/git/diff.py", "git"),
        ("src/ActivityService.php", "activity"),
        ("src/views/heatmap.php", "heatmap"),
        ("style.css", "styles"),
        ("assets/css/site.css", "css"),
        ("index.php", None),
        ("app/Models/User.php", "user"),
        ("billing/invoice.py", "billing"),
        (".github/workflows/ci.yml", None),
        ("tests/test_x.py", "test-x"),
    ],
)
def test_module_for(path: str, expected: str | None) -> None:
    assert PY.module_for(path) == expected


def test_python_package_folder_is_not_a_module_only_when_known() -> None:
    assert (
        ProjectProfile().module_for("src/gitgatekeeper/core/service.py")
        == "gitgatekeeper"
    )
    assert PY.module_for("src/gitgatekeeper/core/service.py") == "core"


def test_user_rules_win_over_inference() -> None:
    profile = ProjectProfile(
        rules=(
            ModuleRule("payments", ("src/billing", "app/**/*Invoice*.php")),
            ModuleRule("ui", ("style.css",)),
        )
    )
    assert profile.module_for("src/billing/x.py") == "payments"
    assert profile.module_for("src/billing") == "payments"
    assert profile.module_for("src/billing2/x.py") != "payments"  # not a prefix
    assert profile.module_for("app/Http/InvoiceController.php") == "payments"
    assert profile.module_for("style.css") == "ui"
    assert profile.module_for("other.css") == "styles"


def test_first_matching_rule_wins() -> None:
    profile = ProjectProfile(
        rules=(ModuleRule("a", ("src",)), ModuleRule("b", ("src/x",)))
    )
    assert profile.module_for("src/x/f.py") == "a"


# -- detection ------------------------------------------------------------------


def test_detects_a_python_src_layout(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "pyproject.toml", "[project]\n")
    write(repo, "src/mypkg/__init__.py", "")
    write(repo, "src/mypkg/core/engine.py", "x = 1\n")
    write(repo, "tests/test_a.py", "")
    commit_all(repo)
    profile = detect_profile(repo)
    assert profile.kinds == ("python",)
    assert profile.python_packages == frozenset({"mypkg"})
    assert profile.languages[0] == "Python"
    assert profile.module_for("src/mypkg/core/engine.py") == "core"
    assert profile.tracked_files == 4


def test_detects_php_and_languages_by_frequency(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "composer.json", "{}")
    for name in ("a", "b", "c"):
        write(repo, f"src/{name}.php", "<?php\n")
    write(repo, "style.css", "")
    commit_all(repo)
    profile = detect_profile(repo)
    assert profile.kinds == ("php",)
    assert profile.languages == ("PHP", "CSS")


def test_nested_markers_do_not_define_the_project(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "vendor/lib/package.json", "{}")
    commit_all(repo)
    assert detect_profile(repo).kinds == ()


def test_untracked_files_are_not_scanned(make_repo: RepoFactory) -> None:
    repo = make_repo("r")
    write(repo, "a.py", "")
    commit_all(repo)
    write(repo, "secret.php", "<?php\n")
    assert detect_profile(repo).tracked_files == 1


def test_detection_never_raises(tmp_path: Path) -> None:
    profile = detect_profile(tmp_path, {"ui": ["style.css"]})  # not a repository
    assert profile.tracked_files == 0
    assert profile.module_for("style.css") == "ui"
    assert detect_profile(tmp_path / "missing").tracked_files == 0


def test_describe_is_plain_data() -> None:
    info = ProjectProfile(
        languages=("PHP",), rules=(ModuleRule("ui", ("x",)),)
    ).describe()
    assert info["languages"] == ["PHP"]
    assert info["modules"] == {"ui": ["x"]}


# -- configuration -------------------------------------------------------------


def project(**kw: object) -> ProjectConfig:
    return ProjectConfig(name="p", path=Path("/tmp/p"), **kw)  # type: ignore[arg-type]


def test_modules_are_optional_and_default_empty() -> None:
    assert project().modules == {}


def test_modules_are_validated() -> None:
    ok = project(modules={"billing": ["src/billing", "app/**/*Invoice*.php"]})
    assert ok.modules["billing"][0] == "src/billing"
    for bad in (
        {"Billing": ["x"]},
        {"bad name": ["x"]},
        {"a": []},
        {"a": [""]},
        {"a": ["/etc"]},
        {"a": ["../x"]},
        {"a": ["src/../../x"]},
    ):
        with pytest.raises(ValidationError):
            project(modules=bad)


def test_modules_round_trip_through_the_config_file(tmp_path: Path) -> None:
    path = tmp_path / "projects.yaml"
    save_config(AppConfig(projects=[project(modules={"ui": ["style.css"]})]), path)
    assert load_config(path).projects[0].modules == {"ui": ["style.css"]}


def test_empty_modules_are_not_written(tmp_path: Path) -> None:
    path = tmp_path / "projects.yaml"
    save_config(AppConfig(projects=[project()]), path)
    assert "modules" not in yaml.safe_load(path.read_text())["projects"][0]
