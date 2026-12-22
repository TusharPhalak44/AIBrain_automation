"""Rotating file logging configuration and rolling 1h error counter."""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Deque

LOG_DIR = Path(__file__).resolve().parents[2] / "logs"


def running_under_pytest() -> bool:
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def log_file_name(base: str) -> str:
    """Tests log to pytest_<base> so their fake plans and errors never mix into the live logs."""
    return f"pytest_{base}" if running_under_pytest() else base


LOG_FILE = LOG_DIR / log_file_name("app.log")
MAX_BYTES = 10 * 1024 * 1024  # 10 MB
BACKUP_COUNT = 5

_configured = False
_config_lock = threading.Lock()


class ErrorCountHandler(logging.Handler):
    """Thread-safe rolling 1-hour counter for ERROR and CRITICAL log records."""

    def __init__(self, window_sec: int = 3600) -> None:
        super().__init__(level=logging.ERROR)
        self._window_sec = window_sec
        self._timestamps: Deque[float] = deque()
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.ERROR:
            return
        now = time.time()
        with self._lock:
            self._timestamps.append(now)
            self._prune_locked(now)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._window_sec
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()

    def count_last_1h(self) -> int:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            return len(self._timestamps)

    def reset(self) -> None:
        with self._lock:
            self._timestamps.clear()


_error_counter_handler = ErrorCountHandler()


def get_error_count_last_1h() -> int:
    """Return number of ERROR/CRITICAL log events recorded in the last 60 minutes."""
    return _error_counter_handler.count_last_1h()


def configure_logging() -> Path:
    """Idempotently configure console + rotating file (10MB x 5) + 1h error counter."""
    global _configured
    with _config_lock:
        if _configured:
            return LOG_FILE

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        root = logging.getLogger()
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)

        fmt = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        # Ensure console handler exists
        if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
            stream_h = logging.StreamHandler()
            stream_h.setLevel(logging.INFO)
            stream_h.setFormatter(fmt)
            root.addHandler(stream_h)

        # Attach rotating file handler (10MB x 5) if not already attached
        target_abs = os.path.abspath(str(LOG_FILE))
        has_rot = any(
            isinstance(h, RotatingFileHandler)
            and os.path.abspath(getattr(h, "baseFilename", "")) == target_abs
            for h in root.handlers
        )
        if not has_rot:
            file_h = RotatingFileHandler(
                filename=str(LOG_FILE),
                maxBytes=MAX_BYTES,
                backupCount=BACKUP_COUNT,
                encoding="utf-8",
            )
            file_h.setLevel(logging.INFO)
            file_h.setFormatter(fmt)
            root.addHandler(file_h)

        # Attach 1-hour error counter handler
        if _error_counter_handler not in root.handlers:
            root.addHandler(_error_counter_handler)

        # Prevent httpx/httpcore from logging request URLs containing secrets/tokens
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

        _configured = True
        return LOG_FILE
