"""Repository discovery, ``gitgatekeeper init`` and the systemd user service."""

from __future__ import annotations

import socket
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gitgatekeeper.cli import main as cli
from gitgatekeeper.cli.main import app
from gitgatekeeper.config import AppConfig, ProjectConfig, load_config, save_config
from gitgatekeeper.core import systemd
from gitgatekeeper.core.discovery import (
    default_roots,
    discover,
    parse_selection,
)

from .conftest import run_git

runner = CliRunner()


@pytest.fixture(autouse=True)
def _wide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.console, "width", 220)


def _repo(parent: Path, name: str, *, remote: str | None = None) -> Path:
    path = parent / name
    path.mkdir(parents=True)
    run_git(path, "init", "-q", "-b", "dev")
    if remote:
        run_git(path, "remote", "add", "origin", remote)
    return path.resolve()


# -- discovery ----------------------------------------------------------
def test_discover_finds_repositories_and_not_their_insides(tmp_path: Path) -> None:
    top = tmp_path / "code"
    outer = _repo(top, "outer")
    _repo(outer, "nested")  # inside a repository: not listed
    _repo(top / "group", "inner", remote="git@github.com:me/inner.git")
    found = discover([top])
    assert [item.name for item in found] == ["inner", "outer"]
    inner = found[0]
    assert inner.branch == "dev"
    assert inner.remote == "git@github.com:me/inner.git"
    assert found[1].remote is None


def test_discover_skips_hidden_dependency_and_deep_folders(tmp_path: Path) -> None:
    top = tmp_path / "code"
    _repo(top / ".hidden", "a")
    _repo(top / "node_modules", "b")
    _repo(top / "l1" / "l2" / "l3", "toodeep")
    ok = _repo(top / "l1" / "l2", "fine")
    assert [item.path for item in discover([top], depth=3)] == [ok]
    assert discover([top], depth=1) == []


def test_discover_does_not_follow_symlinks(tmp_path: Path) -> None:
    top = tmp_path / "code"
    real = _repo(tmp_path / "elsewhere", "real")
    top.mkdir()
    (top / "link").symlink_to(real.parent)
    assert discover([top]) == []


def test_discover_ignores_missing_roots_and_respects_limit(tmp_path: Path) -> None:
    top = tmp_path / "code"
    for name in "abc":
        _repo(top, name)
    assert discover([tmp_path / "nope"]) == []
    assert len(discover([top], limit=2)) == 2


def test_discover_hides_credentials_in_remote(tmp_path: Path) -> None:
    _repo(tmp_path / "c", "r", remote="https://user:s3cret@host.example/x/y.git")
    (item,) = discover([tmp_path / "c"])
    assert item.remote == "https://host.example/x/y.git"
    assert "s3cret" not in repr(item)


def test_default_roots_lists_existing_common_folders(tmp_path: Path) -> None:
    (tmp_path / "Projects").mkdir()
    (tmp_path / "dev").mkdir()
    (tmp_path / "Documents").mkdir()
    assert default_roots(tmp_path) == [tmp_path / "Projects", tmp_path / "dev"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", [0, 1, 2, 3]),
        ("all", [0, 1, 2, 3]),
        ("none", []),
        ("2", [1]),
        ("1,3-4", [0, 2, 3]),
        (" 4 , 1 ", [0, 3]),
        ("2-2", [1]),
    ],
)
def test_parse_selection(text: str, expected: list[int]) -> None:
    assert parse_selection(text, 4) == expected


@pytest.mark.parametrize("text", ["5", "x", "3-1", "1-9", "1,,x"])
def test_parse_selection_rejects_bad_input(text: str) -> None:
    with pytest.raises(ValueError):
        parse_selection(text, 4)


# -- gitgatekeeper init ------------------------------------------------------
def test_init_yes_registers_everything_and_never_overwrites(
    tmp_path: Path, config_path: Path
) -> None:
    top = tmp_path / "code"
    a = _repo(top, "a")
    _repo(top / "g", "b")
    cfg = ["--config", str(config_path)]
    result = runner.invoke(app, ["init", "--root", str(top), "--yes", *cfg])
    assert result.exit_code == 0, result.output
    assert "Registered 2 repositories" in result.output
    config = load_config(config_path)
    assert {p.name for p in config.projects} == {"a", "b"}
    assert config.auto_push is False

    # A second run finds nothing new and leaves the file alone.
    before = config_path.read_text()
    again = runner.invoke(app, ["init", "--root", str(top), "--yes", *cfg])
    assert again.exit_code == 0
    assert "No new repositories" in again.output
    assert config_path.read_text() == before
    assert a in {p.path for p in config.projects}


def test_init_keeps_existing_projects_and_settings(
    tmp_path: Path, config_path: Path
) -> None:
    top = tmp_path / "code"
    mine = _repo(top, "mine")
    _repo(top, "other")
    save_config(
        AppConfig(
            auto_push=True,
            projects=[ProjectConfig(name="mine", path=mine, inactivity_minutes=7)],
        ),
        config_path,
    )
    result = runner.invoke(
        app, ["init", "-r", str(top), "-y", "--config", str(config_path)]
    )
    assert result.exit_code == 0, result.output
    config = load_config(config_path)
    assert config.auto_push is True
    assert [p.name for p in config.projects] == ["mine", "other"]
    assert config.projects[0].inactivity_minutes == 7


def test_init_interactive_selection(tmp_path: Path, config_path: Path) -> None:
    top = tmp_path / "code"
    for name in ("a", "b", "c"):
        _repo(top, name)
    result = runner.invoke(
        app,
        ["init", "-r", str(top), "--config", str(config_path)],
        input="9\n1,3\n",
    )
    assert result.exit_code == 0, result.output
    assert "out of range" in result.output
    assert {p.name for p in load_config(config_path).projects} == {"a", "c"}


def test_init_none_writes_nothing(tmp_path: Path, config_path: Path) -> None:
    top = tmp_path / "code"
    _repo(top, "a")
    result = runner.invoke(
        app, ["init", "-r", str(top), "--config", str(config_path)], input="none\n"
    )
    assert result.exit_code == 0
    assert "Nothing registered" in result.output
    assert not config_path.exists()


def test_init_resolves_name_clashes(tmp_path: Path, config_path: Path) -> None:
    top = tmp_path / "code"
    _repo(top / "one", "app")
    _repo(top / "two", "app")
    result = runner.invoke(
        app, ["init", "-r", str(top), "-y", "--config", str(config_path)]
    )
    assert result.exit_code == 0, result.output
    names = {p.name for p in load_config(config_path).projects}
    assert names == {"app", "two-app"}


def test_init_flags_protected_branch_and_missing_remote(
    tmp_path: Path, config_path: Path
) -> None:
    top = tmp_path / "code"
    repo = _repo(top, "a")
    run_git(repo, "checkout", "-q", "-b", "main")
    result = runner.invoke(
        app, ["init", "-r", str(top), "-y", "--config", str(config_path)]
    )
    assert "protected branch" in result.output
    assert "no remote" in result.output


def test_init_without_known_folders_asks_for_root(
    tmp_path: Path, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "emptyhome"))
    (tmp_path / "emptyhome").mkdir()
    monkeypatch.setattr(cli, "default_roots", lambda: [])
    result = runner.invoke(app, ["init", "--config", str(config_path)])
    assert result.exit_code == 1
    assert "--root" in result.output


def test_init_refuses_invalid_config(tmp_path: Path, config_path: Path) -> None:
    config_path.parent.mkdir(parents=True)
    config_path.write_text("projects: [")
    result = runner.invoke(
        app, ["init", "-r", str(tmp_path), "-y", "--config", str(config_path)]
    )
    assert result.exit_code == 1
    assert config_path.read_text() == "projects: ["


# -- systemd unit -------------------------------------------------------
def test_render_unit_quotes_and_escapes() -> None:
    text = systemd.render_unit(
        Path("/opt/my tools/bin/gitgatekeeper"),
        Path("/home/me/50%/cfg $x.yaml"),
        state_dir=Path("/var/state"),
    )
    assert (
        'ExecStart="/opt/my tools/bin/gitgatekeeper" "start" "--config" '
        '"/home/me/50%%/cfg $$x.yaml" "--state-dir" "/var/state"'
    ) in text
    assert "SSH_AUTH_SOCK" not in text
    assert "WantedBy=default.target" in text
    assert "NoNewPrivileges=true" in text


def test_render_unit_ssh_socket_and_relative_paths() -> None:
    text = systemd.render_unit(
        Path("/bin/gitgatekeeper"),
        Path("/c.yaml"),
        ssh_auth_sock=Path("/run/user/1000/gcr/ssh"),
    )
    assert 'Environment="SSH_AUTH_SOCK=/run/user/1000/gcr/ssh"' in text
    with pytest.raises(systemd.SystemdError, match="absolute"):
        systemd.render_unit(Path("gitgatekeeper"), Path("/c.yaml"))
    with pytest.raises(systemd.SystemdError, match="absolute"):
        systemd.render_unit(Path("/bin/gitgatekeeper"), Path("c.yaml"))


def test_ssh_socket_detection(tmp_path: Path) -> None:
    assert systemd.ssh_socket(tmp_path) is None
    (tmp_path / "gcr").mkdir()
    (tmp_path / "gcr" / "ssh").write_text("not a socket")
    assert systemd.ssh_socket(tmp_path) is None
    (tmp_path / "gcr" / "ssh").unlink()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(tmp_path / "gcr" / "ssh"))
        assert systemd.ssh_socket(tmp_path) == tmp_path / "gcr" / "ssh"


def test_unit_path_follows_xdg_config_home(tmp_path: Path) -> None:
    assert systemd.unit_path({"XDG_CONFIG_HOME": str(tmp_path)}) == (
        tmp_path / "systemd" / "user" / "gitgatekeeper.service"
    )
    assert systemd.unit_path({}).parts[-4:] == (
        ".config",
        "systemd",
        "user",
        "gitgatekeeper.service",
    )


class FakeSystemctl:
    """Records ``systemctl --user`` calls; answers from a script."""

    def __init__(self, *, manager_ok: bool = True, failing: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.manager_ok = manager_ok
        self.failing = failing
        self.answers = {"is-enabled": "enabled", "is-active": "active"}

    def __call__(self, command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        args = list(command)
        self.calls.append(args)
        verb = args[2]
        if verb == "show-environment" and not self.manager_ok:
            return subprocess.CompletedProcess(args, 1, "", "no bus")
        if verb == self.failing:
            return subprocess.CompletedProcess(args, 1, "", "boom")
        return subprocess.CompletedProcess(args, 0, self.answers.get(verb, ""), "")

    @property
    def verbs(self) -> list[list[str]]:
        return [c[2:] for c in self.calls if c[2] != "show-environment"]


def test_install_writes_unit_and_enables(tmp_path: Path) -> None:
    fake = FakeSystemctl()
    path = tmp_path / "u" / "gitgatekeeper.service"
    out = systemd.install("UNIT\n", path=path, run=fake)
    assert out == path
    assert path.read_text() == "UNIT\n"
    assert fake.verbs == [
        ["daemon-reload"],
        ["enable", "--now", "gitgatekeeper.service"],
    ]
    assert all(c[:2] == ["systemctl", "--user"] for c in fake.calls)


def test_install_no_start_only_enables(tmp_path: Path) -> None:
    fake = FakeSystemctl()
    systemd.install("U\n", path=tmp_path / "g.service", start=False, run=fake)
    assert fake.verbs[-1] == ["enable", "gitgatekeeper.service"]


def test_install_refuses_different_unit_without_force(tmp_path: Path) -> None:
    fake = FakeSystemctl()
    path = tmp_path / "g.service"
    path.write_text("mine\n")
    with pytest.raises(systemd.SystemdError, match="--force"):
        systemd.install("new\n", path=path, run=fake)
    assert path.read_text() == "mine\n"
    systemd.install("mine\n", path=path, run=fake)  # identical: fine
    systemd.install("new\n", path=path, force=True, run=fake)
    assert path.read_text() == "new\n"


def test_install_needs_a_reachable_user_manager(tmp_path: Path) -> None:
    fake = FakeSystemctl(manager_ok=False)
    path = tmp_path / "g.service"
    with pytest.raises(systemd.SystemdError, match="not reachable"):
        systemd.install("U\n", path=path, run=fake)
    assert not path.exists()


def test_install_reports_systemctl_failure(tmp_path: Path) -> None:
    fake = FakeSystemctl(failing="enable")
    with pytest.raises(systemd.SystemdError, match="boom"):
        systemd.install("U\n", path=tmp_path / "g.service", run=fake)


def test_uninstall_removes_unit(tmp_path: Path) -> None:
    fake = FakeSystemctl()
    path = tmp_path / "g.service"
    assert systemd.uninstall(path=path, run=fake) is False
    assert fake.calls == []
    path.write_text("U\n")
    assert systemd.uninstall(path=path, run=fake) is True
    assert not path.exists()
    assert fake.verbs == [
        ["disable", "--now", "gitgatekeeper.service"],
        ["daemon-reload"],
    ]


def test_unit_status(tmp_path: Path) -> None:
    fake = FakeSystemctl()
    path = tmp_path / "g.service"
    assert systemd.unit_status(path=path, run=fake).installed is False
    path.write_text("U\n")
    info = systemd.unit_status(path=path, run=fake)
    assert (info.installed, info.enabled, info.active) == (True, "enabled", "active")


# -- gitgatekeeper service ---------------------------------------------------
@pytest.fixture
def fake_systemctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSystemctl:
    fake = FakeSystemctl()
    monkeypatch.setattr(systemd, "_run", fake)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(
        systemd, "find_executable", lambda: Path("/venv/bin/gitgatekeeper")
    )
    monkeypatch.setattr(systemd, "ssh_socket", lambda: None)
    fake.answers["is-active"] = "inactive"
    return fake


def _config_with_project(tmp_path: Path, config_path: Path) -> None:
    repo = _repo(tmp_path / "code", "a")
    save_config(AppConfig(projects=[ProjectConfig(name="a", path=repo)]), config_path)


def test_service_install_uninstall_status(
    tmp_path: Path,
    config_path: Path,
    fake_systemctl: FakeSystemctl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITGATEKEEPER_STATE_DIR")
    # The default state dir is the developer's real one: never look at it.
    monkeypatch.setattr(cli, "_running_pid", lambda state: None)
    _config_with_project(tmp_path, config_path)
    cfg = ["--config", str(config_path)]
    unit = tmp_path / "xdg" / "systemd" / "user" / "gitgatekeeper.service"

    assert "Not installed" in runner.invoke(app, ["service", "status"]).output

    result = runner.invoke(app, ["service", "install", *cfg])
    assert result.exit_code == 0, result.output
    text = unit.read_text()
    assert '"/venv/bin/gitgatekeeper" "start" "--config" ' in text
    assert str(config_path.resolve()) in text
    assert "--state-dir" not in text
    assert "enable-linger" in result.output  # told, never done
    assert not any("linger" in " ".join(c) for c in fake_systemctl.calls)

    fake_systemctl.answers["is-active"] = "active"
    status = runner.invoke(app, ["service", "status"])
    assert "Enabled: enabled" in status.output
    assert "Active: active" in status.output

    gone = runner.invoke(app, ["service", "uninstall"])
    assert gone.exit_code == 0
    assert not unit.exists()
    assert "not installed" in runner.invoke(app, ["service", "uninstall"]).output


def test_service_install_passes_explicit_state_dir(
    tmp_path: Path, config_path: Path, fake_systemctl: FakeSystemctl
) -> None:
    _config_with_project(tmp_path, config_path)
    state = tmp_path / "mystate"
    result = runner.invoke(
        app,
        ["service", "install", "--config", str(config_path), "--state-dir", str(state)],
    )
    assert result.exit_code == 0, result.output
    unit = tmp_path / "xdg" / "systemd" / "user" / "gitgatekeeper.service"
    assert f'"--state-dir" "{state.resolve()}"' in unit.read_text()


def test_service_install_needs_a_project(
    config_path: Path, fake_systemctl: FakeSystemctl
) -> None:
    result = runner.invoke(app, ["service", "install", "--config", str(config_path)])
    assert result.exit_code == 1
    assert "gitgatekeeper init" in result.output
    assert fake_systemctl.calls == []


def test_service_install_refuses_while_foreground_instance_runs(
    tmp_path: Path,
    config_path: Path,
    fake_systemctl: FakeSystemctl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config_with_project(tmp_path, config_path)
    monkeypatch.setattr(cli, "_running_pid", lambda state: 4242)
    cfg = ["--config", str(config_path)]
    refused = runner.invoke(app, ["service", "install", *cfg])
    assert refused.exit_code == 1
    assert "4242" in refused.output
    assert "gitgatekeeper stop" in refused.output
    assert not (tmp_path / "xdg").exists()

    allowed = runner.invoke(app, ["service", "install", "--no-start", *cfg])
    assert allowed.exit_code == 0, allowed.output
    assert fake_systemctl.verbs[-1] == ["enable", "gitgatekeeper.service"]


def test_service_reports_missing_systemd(
    tmp_path: Path, config_path: Path, fake_systemctl: FakeSystemctl
) -> None:
    _config_with_project(tmp_path, config_path)
    fake_systemctl.manager_ok = False
    result = runner.invoke(app, ["service", "install", "--config", str(config_path)])
    assert result.exit_code == 1
    assert "not reachable" in result.output


def test_reinstall_is_allowed_while_the_service_itself_runs(
    tmp_path: Path,
    config_path: Path,
    fake_systemctl: FakeSystemctl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The running instance is the unit's own: re-installing must not be blocked."""
    _config_with_project(tmp_path, config_path)
    cfg = ["--config", str(config_path)]
    assert runner.invoke(app, ["service", "install", "--no-start", *cfg]).exit_code == 0
    fake_systemctl.answers["is-active"] = "active"
    monkeypatch.setattr(cli, "_running_pid", lambda state: 4242)
    result = runner.invoke(app, ["service", "install", "--force", *cfg])
    assert result.exit_code == 0, result.output
