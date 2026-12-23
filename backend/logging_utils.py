"""Logging setup: file-only so we never corrupt the Claude TUI on stdout/stderr."""
from __future__ import annotations

import logging
import os
from pathlib import Path

LOGGER_NAME = "claude-cn-cli"


def setup_logging(log_file: str | Path, debug: bool = False) -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.propagate = False
    logger.setLevel(logging.DEBUG if debug else logging.INFO)
    if logger.handlers:
        return logger
    try:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        handler.setLevel(logging.DEBUG if debug else logging.WARNING)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    except Exception:
        logger.addHandler(logging.NullHandler())
    return logger
