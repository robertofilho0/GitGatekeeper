"""Structured logging: JSON lines, private files, masked credentials."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from gitgatekeeper.logging_setup import (
    configure_logging,
    log_file_path,
    parse_level,
    read_log_tail,
    reset_logging,
)


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    reset_logging()
    yield
    reset_logging()
    logging.getLogger("gitgatekeeper").setLevel(logging.NOTSET)


def _lines(path: Path) -> list[dict[str, str]]:
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_writes_json_lines(tmp_path: Path) -> None:
    path = configure_logging(tmp_path)
    logging.getLogger("gitgatekeeper.test").info("hello %s", "world")
    for handler in logging.getLogger("gitgatekeeper").handlers:
        handler.flush()
    [entry] = _lines(path)
    assert entry["message"] == "hello world"
    assert entry["level"] == "INFO"
    assert entry["logger"] == "gitgatekeeper.test"
    assert entry["ts"].endswith("+00:00")


def test_level_filters(tmp_path: Path) -> None:
    path = configure_logging(tmp_path, "WARNING")
    log = logging.getLogger("gitgatekeeper.test")
    log.info("quiet")
    log.warning("loud")
    assert [e["message"] for e in _lines(path)] == ["loud"]


def test_file_and_directory_are_private(tmp_path: Path) -> None:
    path = configure_logging(tmp_path / "state")
    assert (path.stat().st_mode & 0o777) == 0o600
    assert (path.parent.stat().st_mode & 0o777) == 0o700


def test_credentials_in_urls_are_masked_in_messages_and_tracebacks(
    tmp_path: Path,
) -> None:
    path = configure_logging(tmp_path)
    log = logging.getLogger("gitgatekeeper.test")
    log.error("push to %s failed", "https://bob:s3cr3tpass@example.com/r.git")
    try:
        raise RuntimeError("cannot reach https://bob:s3cr3tpass@example.com/r.git")
    except RuntimeError:
        log.exception("boom")
    text = path.read_text()
    assert "s3cr3tpass" not in text
    assert "example.com" in text


def test_configuring_twice_does_not_duplicate_lines(tmp_path: Path) -> None:
    configure_logging(tmp_path)
    path = configure_logging(tmp_path)
    logging.getLogger("gitgatekeeper.test").info("once")
    assert len(_lines(path)) == 1
    assert len(logging.getLogger("gitgatekeeper").handlers) == 1


def test_console_handler_is_optional_and_masks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(tmp_path, console=True)
    logging.getLogger("gitgatekeeper.test").warning("see https://u:topsecret@h.io/x")
    err = capsys.readouterr().err
    assert "topsecret" not in err
    assert "h.io" in err


def test_reset_removes_only_our_handlers(tmp_path: Path) -> None:
    other = logging.NullHandler()
    logging.getLogger("gitgatekeeper").addHandler(other)
    try:
        configure_logging(tmp_path)
        reset_logging()
        assert logging.getLogger("gitgatekeeper").handlers == [other]
    finally:
        logging.getLogger("gitgatekeeper").removeHandler(other)


def test_parse_level() -> None:
    assert parse_level("debug") == logging.DEBUG
    assert parse_level(" Warning ") == logging.WARNING
    with pytest.raises(ValueError):
        parse_level("loud")


def test_bad_level_does_not_create_files(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        configure_logging(tmp_path / "s", "loud")
    assert not (tmp_path / "s").exists()


def test_read_log_tail(tmp_path: Path) -> None:
    path = log_file_path(tmp_path)
    assert read_log_tail(path, 5) == []
    path.parent.mkdir(parents=True)
    path.write_text("".join(f"line {i}\n" for i in range(1000)))
    assert read_log_tail(path, 3) == ["line 997", "line 998", "line 999"]
    path.write_text("a\nb\n")
    assert read_log_tail(path, 10) == ["a", "b"]
    with pytest.raises(ValueError):
        read_log_tail(path, 0)


def test_rotation_keeps_the_log_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("gitgatekeeper.logging_setup.MAX_LOG_BYTES", 2000)
    path = configure_logging(tmp_path)
    log = logging.getLogger("gitgatekeeper.test")
    for i in range(200):
        log.info("entry %d %s", i, "x" * 50)
    files = sorted(path.parent.glob("gitgatekeeper.log*"))
    assert 1 < len(files) <= 4
    assert all(f.stat().st_size < 4000 for f in files)


@pytest.mark.parametrize(
    "module",
    [
        "gitgatekeeper.storage",
        "gitgatekeeper.core",
        "gitgatekeeper.core.service",
        "gitgatekeeper.logging_setup",
        "gitgatekeeper.cli.main",
    ],
)
def test_every_module_imports_first_in_a_fresh_interpreter(module: str) -> None:
    import subprocess
    import sys

    done = subprocess.run(
        [sys.executable, "-c", f"import {module}"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
