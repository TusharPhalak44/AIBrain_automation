"""Tests never write into the live backend/logs/app.log (their fake plans polluted the 22 Dec review)."""
import os
import subprocess
import sys
from pathlib import Path

from backend.app.core import logging_config

ROOT = Path(__file__).resolve().parents[2]


def test_pytest_logs_to_its_own_file():
    assert logging_config.LOG_FILE.name == "pytest_app.log"
    assert logging_config.log_file_name("research.log") == "pytest_research.log"


def test_live_process_still_logs_to_app_log():
    out = subprocess.run(
        [sys.executable, "-c", "from backend.app.core.logging_config import LOG_FILE; print(LOG_FILE.name)"],
        cwd=str(ROOT), env={k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}, capture_output=True, text=True, timeout=60,
    )
    assert out.stdout.strip() == "app.log", out.stderr[-400:]
