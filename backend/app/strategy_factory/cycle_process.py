"""Run AI research cycles in one persistent child process, away from live trading.

A research cycle is CPU-bound for about two minutes (backtests, walk-forward, stress tests). In a thread of the
backend it holds the GIL, so every database or socket call on the event loop waits for it: 300 small queries took
28.5 s instead of 0.11 s. Scans, stop management, the reconciler and the EA heartbeat stalled for up to two
minutes, and the watchdog reported MySQL as lost. In its own process the cycle cannot slow the live loop.

The child is given the parent's database name, rebinds its engine to it, refuses connections to any other database
and refuses to run a cycle if its engine points elsewhere, so a pytest parent can never send it to the live one.
It logs to its own research.log (pytest_research.log under pytest).
"""

from __future__ import annotations

import json
import logging
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

RESEARCH_LOG_NAME = "research.log"

_expected_db: Optional[str] = None
_env_db_at_start: Optional[str] = None


def _child_init(database_name: str, log_dir: Optional[str], log_name: str = RESEARCH_LOG_NAME) -> None:
    """Runs once in the child before any cycle: same database as the parent, own log file."""
    global _expected_db, _env_db_at_start
    _env_db_at_start = os.environ.get("MYSQL_DATABASE")
    from backend.app.core.config import settings

    settings.MYSQL_DATABASE = database_name
    _expected_db = database_name

    # Unpickling this function imported the package, which already built an engine from the default database.
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    @event.listens_for(Engine, "do_connect")
    def _only_expected_database(dialect, conn_rec, cargs, cparams):
        name = cparams.get("database") or cparams.get("db")
        if dialect.name in ("mysql", "mariadb") and name and name != database_name:
            raise RuntimeError(f"Research child refused to connect to {name!r}; it was given {database_name!r}.")

    from backend.app.db import session as session_mod

    if str(session_mod.engine.url.database or "") != database_name:
        old = session_mod.engine
        session_mod.engine = session_mod.get_engine()
        session_mod.SessionLocal.configure(bind=session_mod.engine)
        old.dispose()
    if log_dir:
        from pathlib import Path

        root = logging.getLogger()
        root.setLevel(logging.INFO)
        handler = RotatingFileHandler(
            str(Path(log_dir) / log_name), maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        root.addHandler(handler)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


def _run_cycle_in_child(kwargs: Dict[str, Any]) -> Dict[str, Any]:
    from backend.app.db.session import SessionLocal, engine

    actual = str(engine.url.database or "")
    if _expected_db is None or actual != _expected_db:
        raise RuntimeError(f"Research child refused: engine database {actual!r} != expected {_expected_db!r}.")

    from backend.app.strategy_factory.research_scheduler import ai_research_scheduler

    with SessionLocal() as db:
        res = ai_research_scheduler.run_single_cycle(db, **kwargs)
    # Only plain data crosses the process boundary
    out = json.loads(json.dumps(res, default=str))
    out["research_pid"] = os.getpid()
    out["research_env_db"] = _env_db_at_start
    return out


class ResearchCycleProcess:
    """Owns the single-worker spawn pool; recreated if the child dies."""

    def __init__(self) -> None:
        self._pool: Optional[ProcessPoolExecutor] = None

    def _ensure_pool(self) -> ProcessPoolExecutor:
        if self._pool is None:
            from backend.app.db.session import engine

            # The child imports db.session, whose import-time bootstrap connects to settings.MYSQL_DATABASE. Settings
            # read the environment before .env, so the child must inherit this process's database name, never .env's.
            os.environ["MYSQL_DATABASE"] = str(engine.url.database)

            try:
                from backend.app.core.logging_config import LOG_DIR, log_file_name

                log_dir: Optional[str] = str(LOG_DIR)
                log_name = log_file_name(RESEARCH_LOG_NAME)
            except Exception:
                log_dir, log_name = None, RESEARCH_LOG_NAME
            self._pool = ProcessPoolExecutor(
                max_workers=1,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_child_init,
                initargs=(str(engine.url.database), log_dir, log_name),
            )
        return self._pool

    async def run(self, **kwargs: Any) -> Dict[str, Any]:
        import asyncio

        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(self._ensure_pool(), _run_cycle_in_child, kwargs)
        except BrokenProcessPool:
            logger.error("AI research child process died; it will be restarted on the next cycle.")
            self.shutdown(terminate=True)
            return {"status": "ERROR", "reason": "RESEARCH_PROCESS_DIED", "trials_consumed": 0, "passed": False}

    def shutdown(self, terminate: bool = False) -> None:
        """Stop the pool; with terminate=True also end a cycle still running (its DB lock goes stale in 30 min)."""
        if self._pool is None:
            return
        procs = list(getattr(self._pool, "_processes", {}).values()) if terminate else []
        self._pool.shutdown(wait=False, cancel_futures=True)
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        self._pool = None
