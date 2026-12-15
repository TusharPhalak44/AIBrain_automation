"""Phase 6 Additional Upgrades Verification Tests.

Verifies:
- 6.2 Automatic Kill Switches (MT5 disconnect mid-position, Daily DD limit, Consecutive losses -> HALTED).
- 6.3 Per-Trade Audit Trail persistence & GET /api/trades/{id}/audit-trail.
- 6.4 Gemini Stage A Plan Cache, NEUTRAL HTF skip (allowing range-fade extreme), and /api/health counters.
- 6.5 Strict OHLCV Data Integrity rejection inside StrategyBacktester.
- 6.6 Startup Config Validation refusing AUTO when broker offset or symbol specs are invalid.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.config import settings
from backend.app.core.startup_validator import validate_startup_auto_readiness
from backend.app.db.models import (
    AppSettings,
    GeminiAnalysisReport,
    SystemHealthEvent,
    TradeLedger,
    TradingPairBot,
)
from backend.app.db.session import auto_bootstrap_database, get_engine, init_db
from backend.app.ai_brain.scheduler import LiveIntervalScheduler
from backend.app.strategy_lab.backtester import StrategyBacktester
from backend.app.strategy_lab.xm_fee_model import XMFeeEngine

TEST_DB_NAME = "xm_trading_v2_test"


@pytest.fixture(scope="module")
def db_session():
    auto_bootstrap_database(TEST_DB_NAME)
    test_uri = (
        f"mysql+pymysql://{settings.MYSQL_USER}:{settings.MYSQL_PASSWORD}"
        f"@{settings.MYSQL_HOST}:{settings.MYSQL_PORT}/{TEST_DB_NAME}?charset=utf8mb4"
    )
    eng = get_engine(test_uri)
    init_db(bind_engine=eng)
    Session = sessionmaker(bind=eng)
    session = Session()
    yield session
    session.close()
    eng.dispose()


def test_62_kill_switches_auto_halt_on_disconnect_dd_and_consec_losses(db_session):
    """Verify MT5 disconnect mid-position, daily DD breach, and consecutive losses auto-HALT."""
    sched = LiveIntervalScheduler()
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig_mode = st.execution_mode
    orig_disc = st.kill_switch_mt5_disconnect_sec
    orig_consec = st.kill_switch_max_consecutive_losses
    orig_dd = st.daily_dd_limit_pct

    try:
        # 1. MT5 disconnect mid-position > N seconds
        st.execution_mode = "AUTO"
        st.kill_switch_mt5_disconnect_sec = 30
        db_session.query(TradeLedger).filter_by(symbol="GOLD#", status="OPEN").delete()
        open_tr = TradeLedger(
            account_type="DEMO", position_id=880001, order_ticket=880001, symbol="GOLD#",
            magic_number=1001, mode="SCALP", direction="BUY", status="OPEN",
            lots=Decimal("0.01"), initial_lots=Decimal("0.01"),
            entry_price=Decimal("2650.00"), sl=Decimal("2645.00"), initial_sl=Decimal("2645.00"),
            tp1=Decimal("2657.00"), tp2=Decimal("2665.00"),
        )
        db_session.add(open_tr)
        db_session.commit()

        t0 = datetime(2026, 5, 5, 10, 0, tzinfo=timezone.utc)
        r1 = sched.evaluate_kill_switches(db_session, mt5_connected=False, now_dt=t0, daily_dd_pct_override=0.0)
        assert r1["tripped"] is False
        r2 = sched.evaluate_kill_switches(db_session, mt5_connected=False, now_dt=t0 + timedelta(seconds=35), daily_dd_pct_override=0.0)
        assert r2["tripped"] is True
        assert r2["type"] == "MT5_DISCONNECT_MID_POSITION"
        db_session.refresh(st)
        assert st.execution_mode == "HALTED"

        # Clean open trade and test Daily DD breach
        db_session.delete(open_tr)
        st.execution_mode = "AUTO"
        st.daily_dd_limit_pct = Decimal("2.50")
        db_session.commit()

        r_dd = sched.evaluate_kill_switches(db_session, mt5_connected=True, now_dt=t0, daily_dd_pct_override=3.1)
        assert r_dd["tripped"] is True
        assert r_dd["type"] == "DAILY_DD_KILL_SWITCH"
        db_session.refresh(st)
        assert st.execution_mode == "HALTED"

        # Test Consecutive Losses kill switch
        st.execution_mode = "AUTO"
        st.kill_switch_max_consecutive_losses = 3
        db_session.query(TradeLedger).filter(TradeLedger.position_id.in_([880010, 880011, 880012])).delete()
        for idx, pid in enumerate([880010, 880011, 880012]):
            db_session.add(TradeLedger(
                account_type="DEMO", position_id=pid, order_ticket=pid, symbol="EURUSD#",
                magic_number=1001, mode="SCALP", direction="BUY", status="CLOSED",
                lots=Decimal("0.01"), initial_lots=Decimal("0.01"),
                entry_price=Decimal("1.1000"), sl=Decimal("1.0980"), initial_sl=Decimal("1.0980"),
                tp1=Decimal("1.1030"), tp2=Decimal("1.1050"),
                net_pnl=Decimal("-10.00"), exit_reason="SL_HIT",
                opened_at_utc=t0 - timedelta(minutes=30 - idx * 5),
                closed_at_utc=t0 - timedelta(minutes=25 - idx * 5),
            ))
        db_session.commit()

        r_cl = sched.evaluate_kill_switches(db_session, mt5_connected=True, now_dt=t0, daily_dd_pct_override=0.5)
        assert r_cl["tripped"] is True
        assert r_cl["type"] == "CONSECUTIVE_LOSS_KILL_SWITCH"
        db_session.refresh(st)
        assert st.execution_mode == "HALTED"
    finally:
        st.execution_mode = orig_mode
        st.kill_switch_mt5_disconnect_sec = orig_disc
        st.kill_switch_max_consecutive_losses = orig_consec
        st.daily_dd_limit_pct = orig_dd
        db_session.commit()


@pytest.mark.asyncio
async def test_63_per_trade_audit_trail_persisted_and_served():
    """Verify _dispatch_auto_order writes structured audit_trail_json and GET /api/trades/{id}/audit-trail returns it."""
    init_db()
    from backend.app.db.session import SessionLocal
    from backend.app.api.server import app

    sched = LiveIntervalScheduler()
    with SessionLocal() as db:
        st = db.query(AppSettings).filter_by(id=1).first()
        orig_paper = st.paper_trading_enabled
        st.paper_trading_enabled = True
        db.commit()
        try:
            rep = GeminiAnalysisReport(
                account_type="DEMO", symbol="GOLD#", market_regime="TRENDING_UP",
                decision="EXECUTE_SCALP", recommended_mode="SCALP",
                confidence=Decimal("0.88"), entry_price=Decimal("2650.00"),
                stop_loss=Decimal("2645.00"), tp1=Decimal("2658.00"), tp2=Decimal("2665.00"),
                thesis_text="Phase 6.3 audit trail test thesis", execution_status="PLANNED",
            )
            db.add(rep)
            db.commit()
            db.refresh(rep)

            await sched._dispatch_auto_order(
                report=rep, symbol="GOLD#", mode="SCALP", magic=1001, direction="BUY",
                lots=0.01, entry=2650.0, sl=2645.0, tp1=2658.0, tp2=2665.0,
                account_type="DEMO", packet=None, db=db, is_limit_order=False,
            )
            tr = (
                db.query(TradeLedger)
                .filter(TradeLedger.symbol == "GOLD#", TradeLedger.account_type == "PAPER")
                .order_by(TradeLedger.id.desc())
                .first()
            )
            assert tr is not None
            assert tr.audit_trail_json is not None
            parsed = json.loads(tr.audit_trail_json)
            assert "plan" in parsed and "gates_passed" in parsed and "gemini_output" in parsed
            trade_id = tr.id
        finally:
            st.paper_trading_enabled = orig_paper
            db.commit()

    client = TestClient(app, headers={"Authorization": f"Bearer {ensure_api_auth_token()}"})
    resp = client.get(f"/api/trades/{trade_id}/audit-trail")
    assert resp.status_code == 200
    body = resp.json()
    assert body["trade_id"] == trade_id
    assert body["audit_trail"]["plan"]["symbol"] == "GOLD#"


def test_64_gemini_cache_neutral_skip_and_health_counters():
    """Verify Stage A M15 cache & NEUTRAL HTF skip policy and lightweight counters on /api/health."""
    sched = LiveIntervalScheduler()
    # 1. NEUTRAL HTF mid-range -> skipped
    skip_n, _ = sched.check_gemini_skip_policy("GOLD#", "2026-05-05T10:15:00Z", "NEUTRAL", dealing_range_pct=50.0)
    assert skip_n is True
    # 2. NEUTRAL HTF at dealing-range extreme (<=15%) -> allowed as range-fade
    skip_rf, _ = sched.check_gemini_skip_policy("GOLD#", "2026-05-05T10:15:00Z", "NEUTRAL", dealing_range_pct=10.0)
    assert skip_rf is False
    # 3. Cached (symbol, m15_bar_time) -> skipped
    sched._stage_a_plan_cache[("GOLD", "2026-05-05T10:15:00Z")] = 123
    skip_c, _ = sched.check_gemini_skip_policy("GOLD#", "2026-05-05T10:15:00Z", "BULLISH", dealing_range_pct=45.0)
    assert skip_c is True

    cnt = sched.get_gemini_call_counters()
    assert cnt["skipped_neutral_htf"] == 1
    assert cnt["skipped_cache"] == 1

    from backend.app.api.server import app
    from backend.app.core.auth import ensure_api_auth_token

    client = TestClient(app)  # /api/health stays open (minimal unauthenticated, detailed authenticated)
    h_unauth = client.get("/api/health")
    assert h_unauth.status_code == 200
    assert "gemini_calls" not in h_unauth.json()
    assert "startup_validation" not in h_unauth.json()

    h_resp = client.get("/api/health", headers={"Authorization": f"Bearer {ensure_api_auth_token()}"})
    assert h_resp.status_code == 200
    h_data = h_resp.json()
    assert "gemini_calls" in h_data
    assert "startup_validation" in h_data


def test_65_backtester_refuses_bad_ohlcv_when_strict(db_session):
    """Strict data integrity check refuses backtesting on anomalous or duplicate OHLCV bars."""
    t0 = datetime(2026, 3, 3, 8, 0, tzinfo=timezone.utc)
    bad_df = pd.DataFrame([
        {"time": t0 + timedelta(minutes=15 * i), "open": 2600.0, "high": 2595.0 if i == 5 else 2602.0, "low": 2598.0, "close": 2601.0}
        for i in range(40)
    ])
    bt = StrategyBacktester(fee_engine=XMFeeEngine(session=db_session), session=db_session)
    with pytest.raises(ValueError, match="OHLCV data integrity check failed"):
        bt.run_backtest(
            strategy_code="DEFAULT_PARAMS={}\ndef evaluate(df,p): return None",
            symbol="GOLD#",
            df=bad_df,
            timeframe="M15",
            strict_data_validation=True,
            save_to_db=False,
        )


def test_66_startup_validator_refuses_auto_on_bad_config(db_session):
    """Startup config validation refuses AUTO (downgrades to MONITOR) if broker offset or specs invalid."""
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig_mode = st.execution_mode
    orig_tz = st.broker_tz_offset_sec
    try:
        st.execution_mode = "AUTO"
        st.broker_tz_offset_sec = 999999  # Invalid offset outside [-43200, 50400]
        db_session.commit()

        res = validate_startup_auto_readiness(db_session, enforce_downgrade=True)
        assert res["auto_ready"] is False
        assert res["downgraded"] is True
        db_session.refresh(st)
        assert st.execution_mode == "MONITOR"
        assert any("broker_tz_offset_sec" in w for w in res["warnings"])
    finally:
        st.execution_mode = orig_mode
        st.broker_tz_offset_sec = orig_tz
        db_session.commit()
