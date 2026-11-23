from __future__ import annotations

from pathlib import Path

import pytest

from gitgatekeeper.config import ConfigError, load_config
from gitgatekeeper.core import ProjectError, ProjectManager

from .conftest import RepoFactory


@pytest.fixture
def manager(config_path: Path) -> ProjectManager:
    return ProjectManager(config_path)


def test_add_persists_project(manager: ProjectManager, make_repo: RepoFactory) -> None:
    repo = make_repo("Nexus")
    project = manager.add(repo)
    assert project.name == "Nexus"
    assert project.path == repo
    assert project.enabled is True
    assert [p.name for p in load_config(manager.config_path).projects] == ["Nexus"]


def test_add_from_subdirectory_stores_root(
    manager: ProjectManager, make_repo: RepoFactory
) -> None:
    repo = make_repo("Nexus")
    sub = repo / "src"
    sub.mkdir()
    assert manager.add(sub).path == repo


def test_add_with_custom_name(manager: ProjectManager, make_repo: RepoFactory) -> None:
    assert manager.add(make_repo("x"), name="Custom").name == "Custom"


def test_add_expands_tilde(
    manager: ProjectManager,
    make_repo: RepoFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = make_repo("home-proj")
    monkeypatch.setenv("HOME", str(repo.parent))
    assert manager.add(Path("~/home-proj")).path == repo


def test_add_nonexistent_path(manager: ProjectManager, tmp_path: Path) -> None:
    with pytest.raises(ProjectError, match="does not exist"):
        manager.add(tmp_path / "ghost")
    assert not manager.config_path.exists()


def test_add_file_path(manager: ProjectManager, tmp_path: Path) -> None:
    file = tmp_path / "f.txt"
    file.write_text("x")
    with pytest.raises(ProjectError, match="not a directory"):
        manager.add(file)


def test_add_non_repository(manager: ProjectManager, tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ProjectError, match="not a Git repository"):
        manager.add(plain)


def test_add_duplicate_path_via_subdirectory(
    manager: ProjectManager, make_repo: RepoFactory
) -> None:
    repo = make_repo("Nexus")
    (repo / "sub").mkdir()
    manager.add(repo)
    with pytest.raises(ProjectError, match="already registered"):
        manager.add(repo / "sub", name="Other")
    assert len(manager.list_projects()) == 1


def test_add_duplicate_name(manager: ProjectManager, make_repo: RepoFactory) -> None:
    first = make_repo("a")
    second = make_repo("b")
    manager.add(first, name="Same")
    with pytest.raises(ProjectError, match="already exists"):
        manager.add(second, name="same")


def test_multiple_projects(manager: ProjectManager, make_repo: RepoFactory) -> None:
    for name in ("one", "two", "three"):
        manager.add(make_repo(name))
    assert [p.name for p in manager.list_projects()] == ["one", "two", "three"]


def test_remove_only_unregisters(
    manager: ProjectManager, make_repo: RepoFactory
) -> None:
    repo = make_repo("Nexus")
    manager.add(repo)
    manager.add(make_repo("Other"))
    manager.remove("nexus")  # case-insensitive
    assert [p.name for p in manager.list_projects()] == ["Other"]
    assert (repo / ".git").is_dir()  # repository untouched


def test_remove_unknown(manager: ProjectManager) -> None:
    with pytest.raises(ProjectError, match="unknown project"):
        manager.remove("ghost")


def test_enable_disable(manager: ProjectManager, make_repo: RepoFactory) -> None:
    manager.add(make_repo("Nexus"))
    manager.set_enabled("Nexus", False)
    assert manager.get("Nexus").enabled is False
    manager.set_enabled("Nexus", True)
    assert manager.get("Nexus").enabled is True


def test_enable_unknown(manager: ProjectManager) -> None:
    with pytest.raises(ProjectError):
        manager.set_enabled("ghost", True)


def test_status_states(manager: ProjectManager, make_repo: RepoFactory) -> None:
    good = make_repo("good")
    gone = make_repo("gone")
    notrepo = make_repo("notrepo")
    off = make_repo("off")
    for repo in (good, gone, notrepo, off):
        manager.add(repo)
    manager.set_enabled("off", False)

    # Break two of them after registration.
    import shutil

    shutil.rmtree(gone)
    shutil.rmtree(notrepo / ".git")

    states = {s.project.name: s.state for s in manager.statuses()}
    assert states == {
        "good": "enabled",
        "gone": "missing",
        "notrepo": "not a git repository",
        "off": "disabled",
    }
    assert manager.status("good").healthy is True
    assert manager.status("gone").healthy is False


def test_status_uses_effective_settings(
    manager: ProjectManager, make_repo: RepoFactory
) -> None:
    manager.add(make_repo("Nexus"))
    status = manager.status("Nexus")
    assert status.inactivity_minutes == 10
    assert status.auto_push is False


def test_corrupt_config_is_not_overwritten(
    manager: ProjectManager, make_repo: RepoFactory
) -> None:
    manager.config_path.parent.mkdir(parents=True)
    manager.config_path.write_text("projects: [", encoding="utf-8")
    with pytest.raises(ConfigError):
        manager.add(make_repo("Nexus"))
    assert manager.config_path.read_text(encoding="utf-8") == "projects: ["
