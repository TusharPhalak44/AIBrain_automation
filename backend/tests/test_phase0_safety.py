"""Phase 0 Verification Gate Tests (0.1 through 0.7)."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from backend.app.api.server import create_app
from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.clock_sync import now_utc
from backend.app.core.config import settings
from backend.app.core.risk_engine import risk_engine
from backend.app.db.models import AppSettings, GeminiAnalysisReport, TradeLedger, TradingPairBot
from backend.app.db.session import get_db, init_db
from backend.app.mt5_bridge.connector import live_challenge_manager, mt5_connector
from backend.app.ai_brain.scheduler import LiveIntervalScheduler
from backend.app.strategy_lab.sandbox import (
    SecurityViolationError,
    StrategySandbox,
    validate_strategy_ast,
)


def _auth_headers() -> dict:
    tok = ensure_api_auth_token()
    return {"Authorization": f"Bearer {tok}"}


def _sample_ohlcv(n: int = 40) -> pd.DataFrame:
    base_time = now_utc() - timedelta(hours=n)
    rows = []
    p = 2650.0
    for i in range(n):
        rows.append(
            {
                "time": base_time + timedelta(hours=i),
                "open": p,
                "high": p + 2.0,
                "low": p - 2.0,
                "close": p + 0.5,
                "tick_volume": 120,
                "spread": 15,
            }
        )
        p += 0.5
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 0.1 API Authentication & Restricted CORS
# ---------------------------------------------------------------------------
def test_01_api_auth_and_cors_enforcement(db_session):
    app = create_app(enable_lifespan_tasks=False)
    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app)

    # /api/health remains open
    r_health = client.get("/api/health")
    assert r_health.status_code == 200

    # Protected /api/* routes reject missing or wrong Bearer token
    r_unauth = client.get("/api/settings")
    assert r_unauth.status_code == 401

    r_bad = client.get("/api/settings", headers={"Authorization": "Bearer wrong-token"})
    assert r_bad.status_code == 401

    # Valid Bearer token succeeds
    r_ok = client.get("/api/settings", headers=_auth_headers())
    assert r_ok.status_code == 200

    # CORS never allows wildcard origin with credentials
    assert "*" not in settings.cors_origins_list
    r_cors = client.options(
        "/api/health",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r_cors.headers.get("access-control-allow-origin") != "*"
    assert r_cors.headers.get("access-control-allow-origin") != "https://evil.example.com"

    # WebSocket /ws/live rejects invalid token and accepts valid query token
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/live?token=bad-token") as ws:
            ws.receive_text()

    tok = ensure_api_auth_token()
    with client.websocket_connect(f"/ws/live?token={tok}") as ws:
        # Connection accepted; immediately close cleanly
        ws.close()


# ---------------------------------------------------------------------------
# 0.2 Real Single-Use, Time-Limited LIVE Confirmation Challenge
# ---------------------------------------------------------------------------
def test_02_real_live_confirmation_challenge(db_session):
    app = create_app(enable_lifespan_tasks=False)
    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app)
    headers = _auth_headers()
    live_challenge_manager.clear()

    # Old static constant MUST be rejected
    r_static = client.post(
        "/api/accounts/switch",
        json={"target_account_type": "LIVE", "confirm_token": "CONFIRM_LIVE_TRADING"},
        headers=headers,
    )
    assert r_static.status_code == 400
    assert "LIVE_CHALLENGE_REQUIRED" in str(r_static.json())

    # Request server challenge
    r_ch = client.post("/api/accounts/live-challenge", headers=headers)
    assert r_ch.status_code == 200
    ch = r_ch.json()
    code = ch["challenge_code"]
    assert len(code) >= 6
    assert ch["expires_in_sec"] == 60

    # Valid challenge passes validation and is consumed (mock MT5 connect)
    with patch.object(mt5_connector, "connect", new=AsyncMock(return_value=(True, "Connected LIVE"))):
        r_ok = client.post(
            "/api/accounts/switch",
            json={"target_account_type": "LIVE", "confirm_token": f"LIVE {code}"},
            headers=headers,
        )
        assert r_ok.status_code == 200

        # Reusing the same challenge code MUST fail (single-use)
        r_reuse = client.post(
            "/api/accounts/switch",
            json={"target_account_type": "LIVE", "confirm_token": f"LIVE {code}"},
            headers=headers,
        )
        assert r_reuse.status_code == 400

    # Expired challenge MUST fail
    ch2 = live_challenge_manager.issue_challenge(ttl_seconds=-1)
    ok_exp, msg_exp = live_challenge_manager.validate_and_consume(f"LIVE {ch2['challenge_code']}")
    assert ok_exp is False
    assert "expired" in msg_exp.lower()


# ---------------------------------------------------------------------------
# 0.3 Fake Ticket Bug Fix & PAPER Isolation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_03_no_fake_ticket_when_mt5_offline_and_paper_mode(db_session):
    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    st.paper_trading_enabled = False
    db_session.commit()

    rep = GeminiAnalysisReport(
        account_type="DEMO",
        symbol="GOLD#",
        market_regime="TRENDING_UP",
        decision="EXECUTE_SCALP",
        recommended_mode="SCALP",
        confidence=Decimal("0.85"),
        entry_price=Decimal("2650.00"),
        stop_loss=Decimal("2645.00"),
        tp1=Decimal("2658.00"),
        tp2=Decimal("2665.00"),
        thesis_text="Test offline abort",
        execution_status="PLANNED",
    )
    db_session.add(rep)
    db_session.commit()

    before_count = db_session.query(TradeLedger).filter_by(symbol="GOLD#", status="OPEN").count()

    with patch.object(mt5_connector, "is_connected", False):
        await sched._dispatch_auto_order(
            report=rep,
            symbol="GOLD#",
            mode="SCALP",
            magic=1001,
            direction="BUY",
            lots=0.02,
            entry=2650.0,
            sl=2645.0,
            tp1=2658.0,
            tp2=2665.0,
            account_type="DEMO",
            db=db_session,
        )

    db_session.refresh(rep)
    assert rep.execution_status == "MT5_OFFLINE"
    assert db_session.query(TradeLedger).filter_by(symbol="GOLD#", status="OPEN").count() == before_count

    # Now enable paper_trading_enabled -> records PAPER row and suppresses Telegram execution alert
    st.paper_trading_enabled = True
    db_session.commit()
    tg_mock = AsyncMock(return_value=True)
    with patch.object(mt5_connector, "is_connected", False), patch(
        "backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_trade_executed", new=tg_mock
    ):
        await sched._dispatch_auto_order(
            report=rep,
            symbol="GOLD#",
            mode="SCALP",
            magic=1001,
            direction="BUY",
            lots=0.02,
            entry=2650.0,
            sl=2645.0,
            tp1=2658.0,
            tp2=2665.0,
            account_type="DEMO",
            db=db_session,
        )

    db_session.refresh(rep)
    assert rep.execution_status == "PAPER_EXECUTED"
    paper_row = (
        db_session.query(TradeLedger)
        .filter_by(symbol="GOLD#", account_type="PAPER", status="OPEN")
        .order_by(TradeLedger.id.desc())
        .first()
    )
    assert paper_row is not None
    tg_mock.assert_not_called()

    # PAPER rows are excluded from live/demo 1-position lock and portfolio caps
    lock_ok, _ = sched._check_symbol_open_position_lock("GOLD#", db_session)
    assert lock_ok is True

    # Cleanup
    db_session.delete(paper_row)
    st.paper_trading_enabled = False
    db_session.commit()


# ---------------------------------------------------------------------------
# 0.4 Execution Modes (AUTO, COPILOT, MONITOR, HALTED) & Staging Expiry
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_04_execution_modes_preserved_and_copilot_staging_expiry(db_session, test_engine):
    st = db_session.query(AppSettings).filter_by(id=1).first()
    # Verify init_db does NOT rewrite COPILOT or MONITOR to AUTO
    for mode in ("COPILOT", "MONITOR", "HALTED", "AUTO"):
        st.execution_mode = mode
        db_session.commit()
        init_db(bind_engine=test_engine)
        db_session.expire_all()
        reloaded = db_session.query(AppSettings).filter_by(id=1).first()
        assert reloaded.execution_mode == mode

    # Verify COPILOT staging creates PLANNED row with expiry, and expired setups cannot be approved
    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    rep = GeminiAnalysisReport(
        account_type="DEMO",
        symbol="EURUSD#",
        market_regime="TRENDING_UP",
        decision="EXECUTE_SCALP",
        recommended_mode="SCALP",
        confidence=Decimal("0.88"),
        entry_price=Decimal("1.1000"),
        stop_loss=Decimal("1.0980"),
        tp1=Decimal("1.1030"),
        tp2=Decimal("1.1060"),
        thesis_text="Copilot staged test",
        execution_status="PLANNED",
    )
    db_session.add(rep)
    db_session.commit()

    staged = await sched._stage_copilot_setup(
        report=rep,
        symbol="EURUSD#",
        mode="SCALP",
        magic=1001,
        direction="BUY",
        lots=0.05,
        entry=1.1000,
        sl=1.0980,
        tp1=1.1030,
        tp2=1.1060,
        account_type="DEMO",
        db=db_session,
    )
    assert staged is not None
    assert staged.status == "PLANNED"
    assert staged.staged_expires_at_utc is not None

    # Force expiry in the past and verify approve rejects it
    staged.staged_expires_at_utc = now_utc() - timedelta(minutes=5)
    db_session.commit()

    ok_app, msg_app = await sched.approve_copilot_setup(staged.id, db=db_session)
    assert ok_app is False
    assert "expired" in msg_app.lower()
    db_session.refresh(staged)
    assert staged.status == "EXPIRED"

    # Reject path works on fresh PLANNED setup
    staged2 = await sched._stage_copilot_setup(
        report=rep,
        symbol="EURUSD#",
        mode="SCALP",
        magic=1001,
        direction="BUY",
        lots=0.05,
        entry=1.1000,
        sl=1.0980,
        tp1=1.1030,
        tp2=1.1060,
        account_type="DEMO",
        db=db_session,
    )
    ok_rej, _ = await sched.reject_copilot_setup(staged2.id, db=db_session)
    assert ok_rej is True
    db_session.refresh(staged2)
    assert staged2.status == "REJECTED"


# ---------------------------------------------------------------------------
# 0.5 Single Source of Truth for Lot Sizing
# ---------------------------------------------------------------------------
def test_05_risk_engine_configurable_cap_and_micro_rules():
    # Custom $25 max dollar cap overrides 1% of $10,000 ($100)
    ok, lots_25, _ = risk_engine.calculate_lot_size(
        equity=10000.0,
        risk_pct=1.0,
        entry_price=2650.0,
        sl_price=2645.0,  # 500 ticks * $1 = $500/lot -> $25 / $500 = 0.05 lot
        contract_size=100.0,
        tick_size=0.01,
        tick_value=1.0,
        max_dollar_risk=25.0,
    )
    assert ok is True
    assert lots_25 == pytest.approx(0.05, abs=1e-4)

    # Micro account configurable rule: $100 equity with 5% cap allows $4 risk (0.01 lot on 4pt Gold SL)
    ok_micro, lots_micro, _ = risk_engine.calculate_lot_size(
        equity=100.0,
        risk_pct=1.0,
        entry_price=2650.0,
        sl_price=2646.0,  # $4 risk at 0.01 lot
        contract_size=100.0,
        tick_size=0.01,
        tick_value=1.0,
        micro_account_equity_threshold=250.0,
        micro_account_max_risk_pct=5.0,
    )
    assert ok_micro is True
    assert lots_micro == 0.01

    # When micro threshold disabled (0), $4 risk exceeds 1.5x $1 ($1.50) and is rejected
    ok_strict, _, _ = risk_engine.calculate_lot_size(
        equity=100.0,
        risk_pct=1.0,
        entry_price=2650.0,
        sl_price=2646.0,
        contract_size=100.0,
        tick_size=0.01,
        tick_value=1.0,
        micro_account_equity_threshold=0.0,
    )
    assert ok_strict is False


# ---------------------------------------------------------------------------
# 0.6 EA PROTECT_ONLY Mode Verification
# ---------------------------------------------------------------------------
def test_06_ea_defaults_to_protect_only_mode():
    with open("mt5_ea/PairChartBot.mq5", "r", encoding="utf-8") as f:
        src = f.read()
    assert "ENUM_MANAGEMENT_MODE" in src
    assert "input ENUM_MANAGEMENT_MODE InpManagementMode = PROTECT_ONLY" in src
    assert "if(InpManagementMode == FULL)" in src


# ---------------------------------------------------------------------------
# 0.7 Hardened AST + Spawn Worker Process Sandbox
# ---------------------------------------------------------------------------
def test_07_sandbox_blocks_pd_eval_format_dunder_and_kills_infinite_loop():
    # 1. pd.eval injection MUST be rejected by AST
    code_pd_eval = '''
DEFAULT_PARAMS = {}
def evaluate(df, params):
    pd.eval("__import__('os').system('echo pwned')")
    return None
'''
    ok1, msg1, _ = validate_strategy_ast(code_pd_eval)
    assert ok1 is False
    assert "eval" in msg1.lower()

    # 2. DataFrame.query / np.ctypeslib / read_clipboard / fromregex MUST be rejected
    for snippet in [
        'df.query("@__builtins__")',
        "np.ctypeslib.as_array([1])",
        "pd.read_clipboard()",
        "np.fromregex('x', 'y', [])",
    ]:
        bad = f"DEFAULT_PARAMS = {{}}\ndef evaluate(df, params):\n    {snippet}\n    return None\n"
        ok_s, _, _ = validate_strategy_ast(bad)
        assert ok_s is False, f"Expected AST rejection for: {snippet}"

    # 3. Format string attribute traversal to dunders MUST be rejected
    code_fmt = '''
DEFAULT_PARAMS = {}
def evaluate(df, params):
    s = "{0.__class__}".format(df)
    return None
'''
    ok2, msg2, _ = validate_strategy_ast(code_fmt)
    assert ok2 is False

    # 4. Infinite loop MUST be killed by spawn worker process timeout
    code_inf = '''
DEFAULT_PARAMS = {}
def evaluate(df, params):
    while True:
        x = 1 + 1
    return None
'''
    df = _sample_ohlcv()
    sb_inf = StrategySandbox(code_inf)
    try:
        with pytest.raises(TimeoutError):
            sb_inf.evaluate(df, timeout_sec=0.8)
        # Worker process must be dead/cleaned up after hard kill
        assert sb_inf._proc is None
    finally:
        sb_inf.close()

    # 5. Valid strategy runs cleanly inside spawn worker process and returns signal dict
    code_valid = '''
DEFAULT_PARAMS = {"mult": 1.5}
def evaluate(df, params):
    c = float(df["close"].iloc[-1])
    a = float(atr(df, 14).iloc[-1])
    return {
        "signal": "BUY",
        "mode": "SCALP",
        "entry": c,
        "sl": round(c - a * params["mult"], 2),
        "tp1": round(c + a * 2.0, 2),
        "tp2": round(c + a * 3.5, 2),
        "reason": "Valid worker signal",
    }
'''
    with StrategySandbox(code_valid) as sb_ok:
        sig = sb_ok.evaluate(df, timeout_sec=5.0)
        assert sig is not None
        assert sig["signal"] == "BUY"
        assert sig["sl"] < sig["entry"] < sig["tp1"] <= sig["tp2"]


# ---------------------------------------------------------------------------
# 0.7 Regression: DEMO Default Fallback, Guardrail Account Isolation & Pattern Dedup
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_07_demo_fallback_guardrail_isolation_and_pattern_dedup(db_session):
    from backend.app.ai_brain.forensic_learner import forensic_learner
    from backend.app.db.models import PairPatternMemory

    st = db_session.query(AppSettings).filter_by(id=1).first()
    st.active_account_type = "LIVE"
    db_session.commit()

    # Switching back to DEMO succeeds safely even if MT5 is offline
    with patch.object(mt5_connector, "connect", new=AsyncMock(return_value=(False, "MT5 offline"))):
        ok, res = await mt5_connector.switch_account_profile("DEMO")
        assert ok is True
        assert res["active_account_type"] == "DEMO"

    db_session.expire_all()
    st = db_session.query(AppSettings).filter_by(id=1).first()
    assert st.active_account_type == "DEMO"

    # Guardrail status must strictly isolate active account_type (DEMO vs LIVE)
    db_session.query(TradeLedger).delete()
    db_session.add(
        TradeLedger(
            account_type="LIVE",
            position_id=990001,
            symbol="GOLD#",
            magic_number=1001,
            mode="SCALP",
            direction="BUY",
            status="OPEN",
            lots=Decimal("0.01"),
            initial_lots=Decimal("0.01"),
            entry_price=Decimal("3000.00"),
            sl=Decimal("2990.00"),
            initial_sl=Decimal("2990.00"),
            tp1=Decimal("3015.00"),
            tp2=Decimal("3025.00"),
        )
    )
    db_session.commit()

    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    gr = sched.get_guardrail_status(db_session)
    assert gr["is_demo"] is True
    assert gr["open_positions_count"] == 0

    # PairPatternMemory must deduplicate duplicate pattern tags within a single trade
    db_session.query(PairPatternMemory).filter_by(symbol="USDJPY#").delete()
    t_closed = TradeLedger(
        account_type="DEMO",
        position_id=990002,
        symbol="USDJPY#",
        magic_number=1001,
        mode="SCALP",
        direction="BUY",
        status="CLOSED",
        lots=Decimal("0.01"),
        initial_lots=Decimal("0.01"),
        entry_price=Decimal("150.000"),
        sl=Decimal("149.500"),
        initial_sl=Decimal("149.500"),
        tp1=Decimal("150.750"),
        tp2=Decimal("151.000"),
        net_pnl=Decimal("12.50"),
        r_multiple=Decimal("1.50"),
        detected_patterns_json='["SUPPLY_DEMAND_ORDER_BLOCK", "SUPPLY_DEMAND_ORDER_BLOCK"]',
    )
    db_session.add(t_closed)
    db_session.commit()

    forensic_learner.update_pattern_memory_on_trade_close(t_closed.id, db=db_session)
    rows = (
        db_session.query(PairPatternMemory)
        .filter_by(symbol="USDJPY#", mode="SCALP", pattern_signature="SUPPLY_DEMAND_ORDER_BLOCK")
        .all()
    )
    assert len(rows) == 1
    assert rows[0].wins == 1

    # Clean up test-inserted open/closed trades so subsequent tests start clean
    db_session.query(TradeLedger).filter(TradeLedger.position_id.in_([990001, 990002])).delete(synchronize_session=False)
    db_session.commit()
