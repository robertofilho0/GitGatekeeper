"""Structured (JSON lines) logging with credentials masked.

The service writes ``logs/gitgatekeeper.log`` in the state directory: one JSON object
per line, rotated by size, readable only by the user. Whatever is logged, any
``user:secret@`` inside a URL is masked before it reaches a handler.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from gitgatekeeper.core.push_engine import mask_url_credentials

LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "gitgatekeeper.log"
MAX_LOG_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3
_HANDLER_TAG = "_gitgatekeeper_handler"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, str] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": mask_url_credentials(record.getMessage()),
        }
        if record.exc_info:
            entry["exception"] = mask_url_credentials(
                self.formatException(record.exc_info)
            )
        return json.dumps(entry, ensure_ascii=False)


class MaskingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return mask_url_credentials(super().format(record))


def parse_level(name: str) -> int:
    level = logging.getLevelName(name.strip().upper())
    if not isinstance(level, int):
        raise ValueError(f"unknown log level: {name!r}")
    return level


def log_file_path(state_dir: Path) -> Path:
    return state_dir / LOG_DIR_NAME / LOG_FILE_NAME


def configure_logging(
    state_dir: Path, level: str | int = "INFO", *, console: bool = False
) -> Path:
    """Send GitGatekeeper's logs to the rotating JSON file (and optionally stderr).

    Safe to call more than once: earlier GitGatekeeper handlers are replaced.
    Returns the log file path.
    """
    resolved = parse_level(level) if isinstance(level, str) else level
    path = log_file_path(state_dir)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC, 0o600))

    reset_logging()
    logger = logging.getLogger("gitgatekeeper")
    logger.setLevel(resolved)

    file_handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=MAX_LOG_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
    )
    file_handler.setFormatter(JsonFormatter())
    _tag(file_handler)
    logger.addHandler(file_handler)

    if console:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(
            MaskingFormatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
        )
        _tag(stream)
        logger.addHandler(stream)
    return path


def reset_logging() -> None:
    """Remove the handlers installed by :func:`configure_logging`."""
    logger = logging.getLogger("gitgatekeeper")
    for handler in list(logger.handlers):
        if getattr(handler, _HANDLER_TAG, False):
            logger.removeHandler(handler)
            handler.close()


def _tag(handler: logging.Handler) -> None:
    setattr(handler, _HANDLER_TAG, True)


def read_log_tail(path: Path, lines: int) -> list[str]:
    """The last ``lines`` lines of a log file ([] if it does not exist)."""
    if lines < 1:
        raise ValueError("lines must be at least 1")
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            chunk = min(size, max(8192, lines * 400))
            handle.seek(size - chunk)
            data = handle.read()
    except OSError:
        return []
    text = data.decode("utf-8", "replace").splitlines()
    if chunk < size and text:
        text = text[1:]  # the first line may be cut in half
    return text[-lines:]
