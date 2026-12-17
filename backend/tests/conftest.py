"""Pytest Configuration and Isolated Test Database Fixtures."""

import os
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from backend.app.core.config import settings
from backend.app.db.base import Base
from backend.app.db.session import auto_bootstrap_database, init_db

TEST_DB_NAME = "xm_trading_v2_test"


def _assert_isolated_test_db(engine) -> None:
    """Hard safety lock: pytest MUST NEVER run against live xm_trading_v2."""
    assert TEST_DB_NAME == "xm_trading_v2_test", f"Unsafe TEST_DB_NAME={TEST_DB_NAME!r}"
    url_db = str(getattr(engine.url, "database", "") or "")
    assert url_db == "xm_trading_v2_test", (
        f"SAFETY ABORT: pytest engine database is {url_db!r}, expected 'xm_trading_v2_test'."
    )
    with engine.connect() as conn:
        active_db = str(conn.execute(text("SELECT DATABASE()")).scalar() or "")
    assert active_db == "xm_trading_v2_test", (
        f"SAFETY ABORT: MySQL SELECT DATABASE() returned {active_db!r}, expected 'xm_trading_v2_test'."
    )


def _drop_all_safe(engine) -> None:
    """Drop all tables on xm_trading_v2_test cleanly regardless of FK drop ordering."""
    _assert_isolated_test_db(engine)
    with engine.begin() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS = 0;"))
        try:
            Base.metadata.drop_all(bind=conn)
        finally:
            conn.execute(text("SET FOREIGN_KEY_CHECKS = 1;"))


@pytest.fixture(scope="session", autouse=True)
def test_engine():
    """Ensure isolated test database exists, bind SessionLocal to it, and create all tables."""
    import backend.app.db.session as db_session_mod

    assert TEST_DB_NAME == "xm_trading_v2_test", "TEST_DB_NAME must strictly be xm_trading_v2_test"
    base_uri = str(settings.mysql_base_uri).rstrip("/")
    # Clean slate on xm_trading_v2_test even if a prior pytest run was interrupted mid-DDL
    admin_engine = create_engine(f"{base_uri}/", pool_pre_ping=True)
    with admin_engine.begin() as conn:
        conn.execute(text("DROP DATABASE IF EXISTS `xm_trading_v2_test`;"))
        conn.execute(text("CREATE DATABASE `xm_trading_v2_test` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"))
    admin_engine.dispose()

    test_uri = f"{base_uri}/{TEST_DB_NAME}?charset=utf8mb4"
    engine = create_engine(test_uri, pool_pre_ping=True)
    _assert_isolated_test_db(engine)
    Base.metadata.create_all(bind=engine)
    init_db(bind_engine=engine)

    # Rebind SessionLocal and engine in-place so NO test code can ever leak into production xm_trading_v2
    orig_engine = db_session_mod.engine
    db_session_mod.engine = engine
    db_session_mod.SessionLocal.configure(bind=engine)

    yield engine

    # Restore original bindings before tearing down test DB
    db_session_mod.engine = orig_engine
    db_session_mod.SessionLocal.configure(bind=orig_engine)
    _drop_all_safe(engine)
    engine.dispose()


@pytest.fixture
def db_session(test_engine):
    """Provide a fresh isolated database session for each test."""
    from sqlalchemy import inspect as sa_inspect
    _assert_isolated_test_db(test_engine)
    if not sa_inspect(test_engine).has_table("trading_pair_bots"):
        Base.metadata.create_all(bind=test_engine)
        init_db(bind_engine=test_engine)
    session_factory = sessionmaker(bind=test_engine)
    session = session_factory()
    assert str(getattr(session.get_bind().url, "database", "") or "") == "xm_trading_v2_test"
    yield session
    session.close()


@pytest.fixture
def temp_spool_file(tmp_path):
    """Provide an isolated temporary spool file path."""
    return tmp_path / "test_mysql_recovery_spool.jsonl"


@pytest.fixture(autouse=True)
def block_real_gemini_network(monkeypatch):
    """Never let pytest hit generativelanguage.googleapis.com (blocks 401 noise in app.log)."""
    from unittest.mock import MagicMock

    def _fake_client(*args, **kwargs):
        client = MagicMock()
        client.vertexai = bool(kwargs.get("vertexai", False))
        resp = MagicMock()
        resp.text = "CONNECTED"
        resp.usage_metadata = None
        client.models.generate_content.return_value = resp
        client.models.list.return_value = []
        return client

    monkeypatch.setattr("google.genai.Client", _fake_client)
    monkeypatch.setattr("backend.app.ai_brain.gemini_supervisor.genai.Client", _fake_client)
    try:
        monkeypatch.setattr("backend.app.api.routes.settings.genai.Client", _fake_client)
    except Exception:
        pass
    # Clear any cached live clients so tests cannot reuse a real connection.
    try:
        from backend.app.ai_brain.gemini_supervisor import gemini_supervisor
        gemini_supervisor._client = None
        gemini_supervisor._screen_client = None
        gemini_supervisor._cached_api_key = None
        gemini_supervisor._cached_screen_api_key = None
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def reset_scheduler_state():
    """Ensure singleton scheduler, RiskGovernor, and AppSettings mode do not leak between tests."""
    from backend.app.ai_brain.scheduler import scheduler
    from backend.app.core.hardening import divergence_lock
    from backend.app.core.risk_governor import risk_governor
    from backend.app.data_layer.cost_history import cost_history_service
    from backend.app.db.models import AIResearchConfig, AppSettings, RiskGovernorState, SpreadCostProfile, SymbolCostSpec
    from backend.app.db.session import SessionLocal

    def _clear():
        scheduler.circuit_breaker_tripped = False
        scheduler.circuit_breaker_until_utc = None
        scheduler.circuit_breaker_reason = None
        divergence_lock.reset()
        risk_governor._mt5_disconnect_since_utc = None
        risk_governor.reset_breach_streaks()
        cost_history_service.clear_cache()
        try:
            with SessionLocal() as db:
                db.query(RiskGovernorState).delete(synchronize_session=False)
                db.query(SpreadCostProfile).delete(synchronize_session=False)
                db.query(SymbolCostSpec).delete(synchronize_session=False)
                st = db.query(AppSettings).filter_by(id=1).first()
                if st is not None:
                    st.execution_mode = "AUTO"
                    st.active_account_type = "DEMO"
                rc = db.query(AIResearchConfig).filter_by(id=1).first()
                if rc is not None:
                    rc.active_lock_owner = None
                    rc.active_lock_acquired_at_utc = None
                    rc.new_setup_budget_pct = 30
                    rc.dq_blocked_pairs_json = "{}"
                db.commit()
        except Exception:
            pass

    _clear()
    yield
    _clear()

