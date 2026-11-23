from __future__ import annotations

from pathlib import Path

import pytest

from gitgatekeeper.config import (
    AppConfig,
    ConfigError,
    ProjectConfig,
    default_config_path,
    load_config,
    save_config,
)
from gitgatekeeper.config.loader import CONFIG_ENV_VAR


def test_missing_file_yields_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path / "nope.yaml")
    assert config.projects == []
    assert config.inactivity_minutes == 10
    assert config.auto_push is False


def test_empty_file_yields_defaults(tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("", encoding="utf-8")
    assert load_config(path) == AppConfig()


def test_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    config = AppConfig(
        inactivity_minutes=15,
        projects=[
            ProjectConfig(name="A", path=Path("/tmp/a"), inactivity_minutes=3),
            ProjectConfig(name="B", path=Path("/tmp/b"), enabled=False),
        ],
    )
    save_config(config, path)
    assert load_config(path) == config


def test_save_leaves_no_temp_files(tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    save_config(AppConfig(), path)
    assert [p.name for p in tmp_path.iterdir()] == ["c.yaml"]


@pytest.mark.parametrize(
    "content",
    [
        "projects: [",  # malformed YAML
        "- just\n- a list\n",  # wrong top-level type
        "projects:\n  - name: A\n    path: relative/dir\n",  # relative path
        "projects:\n  - name: A\n    path: /tmp/a\n    bogus: 1\n",  # extra key
        "inactivity_minutes: 0\n",  # out of range
        "inactivity_minutes: abc\n",  # wrong type
        "projects:\n  - name: ''\n    path: /tmp/a\n",  # blank name
    ],
)
def test_invalid_config_raises(tmp_path: Path, content: str) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_duplicate_names_rejected_case_insensitive() -> None:
    with pytest.raises(ValueError, match="duplicate project name"):
        AppConfig(
            projects=[
                ProjectConfig(name="Nexus", path=Path("/tmp/a")),
                ProjectConfig(name="nexus", path=Path("/tmp/b")),
            ]
        )


def test_duplicate_paths_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate project path"):
        AppConfig(
            projects=[
                ProjectConfig(name="A", path=Path("/tmp/a")),
                ProjectConfig(name="B", path=Path("/tmp/a")),
            ]
        )


def test_per_project_overrides() -> None:
    project = ProjectConfig(
        name="A", path=Path("/tmp/a"), inactivity_minutes=2, auto_push=True
    )
    other = ProjectConfig(name="B", path=Path("/tmp/b"))
    config = AppConfig(inactivity_minutes=20, projects=[project, other])
    assert config.effective_inactivity_minutes(project) == 2
    assert config.effective_inactivity_minutes(other) == 20
    assert config.effective_auto_push(project) is True
    assert config.effective_auto_push(other) is False


def test_default_config_path_env_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "x.yaml"
    monkeypatch.setenv(CONFIG_ENV_VAR, str(target))
    assert default_config_path() == target.resolve()


def test_default_config_path_prefers_local_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "config").mkdir()
    local = tmp_path / "config" / "projects.yaml"
    local.write_text("projects: []\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert default_config_path() == local.resolve()


def _local_and_user(tmp_path: Path, local_text: str) -> tuple[Path, Path]:
    (tmp_path / "config").mkdir()
    local = tmp_path / "config" / "projects.yaml"
    local.write_text(local_text, encoding="utf-8")
    user = tmp_path / "home" / ".config" / "gitgatekeeper" / "projects.yaml"
    user.parent.mkdir(parents=True)
    user.write_text("projects: []\n", encoding="utf-8")
    return local, user


def test_empty_local_config_does_not_hide_the_user_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _local, user = _local_and_user(tmp_path, "projects: []\n")
    monkeypatch.chdir(tmp_path)
    assert default_config_path() == user


def test_local_config_that_watches_a_project_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = tmp_path / "r"
    repo.mkdir()
    local, _user = _local_and_user(
        tmp_path, f"projects:\n  - name: r\n    path: {repo}\n"
    )
    monkeypatch.chdir(tmp_path)
    assert default_config_path() == local.resolve()


def test_broken_local_config_is_still_chosen_so_its_error_shows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    local, _user = _local_and_user(tmp_path, "projects: [unclosed\n")
    monkeypatch.chdir(tmp_path)
    assert default_config_path() == local.resolve()


def test_disabled_projects_do_not_count_as_watching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = tmp_path / "r"
    repo.mkdir()
    _local, user = _local_and_user(
        tmp_path,
        f"projects:\n  - name: r\n    path: {repo}\n    enabled: false\n",
    )
    monkeypatch.chdir(tmp_path)
    assert default_config_path() == user
