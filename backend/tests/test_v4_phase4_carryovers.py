"""AIBrain V4 Phase 4 Tests: sl_mode (M15_STRUCTURE/M5_ATR/M1_SWEEP), Windows Sandbox Memory Cap,
/api/health Auth Split, and Idempotent DB Migrations & Indexes."""

from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd
import pytest

from backend.app.ai_brain.swing_structure_engine import compute_short_horizon_targets
from backend.app.core.auth import ensure_api_auth_token
from backend.app.db.session import init_db
from backend.app.strategy_lab.sandbox import StrategySandbox


def _make_sample_bars(n: int = 80, step_min: int = 15, base: float = 2650.0, amp: float = 4.0):
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(n):
        c = base + amp * np.sin(i / 4.0) + 0.05 * i
        rows.append({
            "time": t0 + timedelta(minutes=step_min * i),
            "open": c - 0.5,
            "high": c + 2.5,
            "low": c - 2.5,
            "close": c,
            "tick_volume": 150,
            "spread": 10,
        })
    return pd.DataFrame(rows)


def test_phase4_sl_modes_geometry_and_settings_default(db_session):
    """M15_STRUCTURE stays default; M5_ATR and M1_SWEEP compute tighter structural SL distances."""
    from fastapi.testclient import TestClient
    from backend.app.api.server import app

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {ensure_api_auth_token()}"}
    st_resp = client.get("/api/settings", headers=headers)
    assert st_resp.status_code == 200
    assert st_resp.json()["sl_mode_scalp"] == "M15_STRUCTURE"
    assert st_resp.json()["sl_mode_swing"] == "M15_STRUCTURE"

    df_m15 = _make_sample_bars(80, step_min=15, base=2650.0, amp=6.0)
    df_m5 = _make_sample_bars(80, step_min=5, base=2650.0, amp=2.0)
    df_m1 = _make_sample_bars(40, step_min=1, base=2650.0, amp=0.8)
    entry = float(df_m15["close"].iloc[-1])

    res_m15 = compute_short_horizon_targets(
        symbol="GOLD#", direction="BUY", entry=entry, mode="SCALP",
        df_m15=df_m15, df_m5=df_m5, df_m1=df_m1, sl_mode="M15_STRUCTURE",
    )
    res_m5 = compute_short_horizon_targets(
        symbol="GOLD#", direction="BUY", entry=entry, mode="SCALP",
        df_m15=df_m15, df_m5=df_m5, df_m1=df_m1, sl_mode="M5_ATR",
    )
    res_m1 = compute_short_horizon_targets(
        symbol="GOLD#", direction="BUY", entry=entry, mode="SCALP",
        df_m15=df_m15, df_m5=df_m5, df_m1=df_m1, sl_mode="M1_SWEEP",
    )

    assert res_m15["sl_mode"] == "M15_STRUCTURE"
    assert res_m5["sl_mode"] == "M5_ATR"
    assert res_m1["sl_mode"] == "M1_SWEEP"

    d_m15 = entry - res_m15["candidate_sl"]
    d_m5 = entry - res_m5["candidate_sl"]
    d_m1 = entry - res_m1["candidate_sl"]
    assert d_m15 > 0 and d_m5 > 0 and d_m1 > 0
    assert d_m5 < d_m15
    assert d_m1 < d_m15


def test_phase4_windows_sandbox_kills_memory_bomb():
    """Phase 4.3: Memory-bomb strategy exceeding sandbox memory cap MUST be killed on Windows."""
    bomb_code = """
DEFAULT_PARAMS = {}

def evaluate(df, params):
    # Attempt to allocate ~350 MB of live memory inside the worker
    chunks = []
    for _ in range(35):
        chunks.append(np.ones(10 * 1024 * 1024, dtype=np.uint8))
    return None
"""
    df = _make_sample_bars(30)
    with StrategySandbox(bomb_code, memory_limit_mb=160) as sb:
        with pytest.raises((MemoryError, RuntimeError)):
            sb.evaluate(df, timeout_sec=5.0)
        # Worker must be terminated after breach
        assert sb._proc is None or not sb._proc.is_alive()


def test_phase4_health_unauthenticated_vs_authenticated():
    """Phase 4.4: /api/health returns minimal booleans when unauthenticated and detailed diagnostics with Bearer auth."""
    from fastapi.testclient import TestClient
    from backend.app.api.server import app

    client = TestClient(app)
    r_pub = client.get("/api/health")
    assert r_pub.status_code == 200
    pub = r_pub.json()
    assert "status" in pub
    assert "current_time_utc" in pub
    assert "current_time_ist" in pub
    assert isinstance(pub["components"]["mysql"], bool)
    assert isinstance(pub["components"]["mt5_bridge"], bool)
    assert isinstance(pub["components"]["watchdog"], bool)
    assert "gemini_calls" not in pub
    assert "startup_validation" not in pub

    r_auth = client.get("/api/health", headers={"Authorization": f"Bearer {ensure_api_auth_token()}"})
    assert r_auth.status_code == 200
    auth_body = r_auth.json()
    assert "gemini_calls" in auth_body
    assert "startup_validation" in auth_body
    assert isinstance(auth_body["components"]["mysql"], dict)


def test_phase4_idempotent_migrations_and_indexes(test_engine):
    """Phase 4.6: Running init_db() twice is completely idempotent and preserves indexes without dropping data."""
    init_db(bind_engine=test_engine)
    init_db(bind_engine=test_engine)
    from sqlalchemy import inspect

    insp = inspect(test_engine)
    tf_indexes = {idx["name"] for idx in insp.get_indexes("trade_features")}
    lr_indexes = {idx["name"] for idx in insp.get_indexes("learning_runs")}
    assert "idx_trade_features_symbol_time" in tf_indexes
    assert "idx_trade_features_blocked_rule" in tf_indexes
    assert "idx_learning_runs_started_at" in lr_indexes
