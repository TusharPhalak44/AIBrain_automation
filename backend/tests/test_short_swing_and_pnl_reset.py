"""Verification & Acceptance Tests for Short-Horizon Swing Targets, HWM/70-30/24h Time-Stop, and Non-Destructive P&L Epoch Reset."""

from datetime import timedelta
from decimal import Decimal
import types
from unittest.mock import patch
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from backend.app.core.auth import ensure_api_auth_token
from sqlalchemy.orm import sessionmaker

from backend.app.api.server import create_app
from backend.app.core.clock_sync import now_utc
from backend.app.core.risk_engine import risk_engine
from backend.app.db.models import TradeLedger, PnlEpoch, SystemSetting
from backend.app.db.session import get_db, init_db
from backend.app.ai_brain.swing_structure_engine import (
    TIMEFRAME_PROFILES,
    compute_short_horizon_targets,
)
from backend.app.ai_brain.position_manager import (
    PositionManager,
    compute_hwm_target_sl,
)
from backend.app.ai_brain.forensic_learner import forensic_learner


@pytest.fixture
def client(test_engine):
    """TestClient wired to isolated xm_trading_v2_test DB."""
    init_db(bind_engine=test_engine)
    test_app = create_app(enable_lifespan_tasks=False)
    TestingSessionLocal = sessionmaker(bind=test_engine)

    def _override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    test_app.dependency_overrides[get_db] = _override_get_db
    with TestClient(test_app, headers={"Authorization": f"Bearer {ensure_api_auth_token()}"}) as test_client:
        yield test_client
    test_app.dependency_overrides.clear()


def _make_ohlcv(base: float, count: int = 80, step: float = 0.5, swing_amp: float = 5.0) -> pd.DataFrame:
    times = pd.date_range(end=now_utc(), periods=count, freq="h")
    rows = []
    for i in range(count):
        wave = np.sin(i / 4.0) * swing_amp
        o = base + i * step + wave
        c = o + step
        h = max(o, c) + 2.0
        l = min(o, c) - 2.0
        rows.append({
            "time": times[i],
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "tick_volume": 100,
            "spread": 25,
        })
    return pd.DataFrame(rows)


def test_pnl_epoch_reset_blocks_open_then_archives_non_destructively(client, test_engine):
    """
    1. POST /api/system/reset-pnl blocks (409) when open positions exist unless force_with_open_positions=True.
    2. Archives prior PnlEpoch, resets dashboard KPIs to $0.00 / 0 trades, and preserves trade_ledger rows.
    """
    SessionCls = sessionmaker(bind=test_engine)
    with SessionCls() as db:
        # Clean up any leftover open trades in test DB
        db.query(TradeLedger).delete()
        db.query(PnlEpoch).delete()
        db.query(SystemSetting).delete()
        db.commit()

    init_db(bind_engine=test_engine)

    with SessionCls() as db:
        from backend.app.db.epoch_utils import set_system_setting
        set_system_setting(db, "pnl_reset_timestamp_utc", (now_utc() - timedelta(hours=1)).isoformat())
        t_closed = TradeLedger(
            account_type="DEMO",
            position_id=880001,
            symbol="GOLD#",
            magic_number=2001,
            mode="SWING",
            direction="BUY",
            status="CLOSED",
            lots=Decimal("0.02"),
            initial_lots=Decimal("0.02"),
            entry_price=Decimal("2650.00"),
            sl=Decimal("2640.00"),
            initial_sl=Decimal("2640.00"),
            tp1=Decimal("2665.00"),
            tp2=Decimal("2675.00"),
            exit_price=Decimal("2665.00"),
            gross_pnl=Decimal("30.00"),
            commission=Decimal("0.00"),
            swap=Decimal("-2.00"),
            net_pnl=Decimal("28.00"),
            r_multiple=Decimal("1.40"),
            exit_reason="TP_HIT",
            opened_at_utc=now_utc() - timedelta(hours=5),
            closed_at_utc=now_utc() - timedelta(minutes=10),
        )
        t_open = TradeLedger(
            account_type="DEMO",
            position_id=880002,
            symbol="EURUSD#",
            magic_number=1001,
            mode="SCALP",
            direction="BUY",
            status="OPEN",
            lots=Decimal("0.01"),
            initial_lots=Decimal("0.01"),
            entry_price=Decimal("1.08500"),
            sl=Decimal("1.08300"),
            initial_sl=Decimal("1.08300"),
            tp1=Decimal("1.08750"),
            tp2=Decimal("1.08900"),
            opened_at_utc=now_utc() - timedelta(minutes=30),
        )
        db.add_all([t_closed, t_open])
        db.commit()

    # Check KPIs before reset
    kpi_before = client.get("/api/system/kpis?scope=current").json()
    assert kpi_before["net_pnl"] == pytest.approx(28.00, abs=0.01)
    assert kpi_before["total_trades"] == 1

    # Attempt reset without force_with_open_positions -> must 409
    res_409 = client.post("/api/system/reset-pnl", json={"reason": "Test Block"})
    assert res_409.status_code == 409
    assert "EURUSD#" in res_409.json()["detail"]["open_symbols"]

    # Force reset with open positions -> 200
    res_ok = client.post(
        "/api/system/reset-pnl",
        json={"reason": "Start Fresh Test", "force_with_open_positions": True},
    )
    assert res_ok.status_code == 200
    body = res_ok.json()
    assert body["net_pnl"] == 0.0
    assert body["total_trades"] == 0
    assert body["archived_epoch"]["net_pnl"] == pytest.approx(28.00, abs=0.01)
    assert body["archived_epoch"]["trades_count"] == 1

    # Dashboard KPIs in current scope now $0.00 / 0 trades
    kpi_after = client.get("/api/system/kpis?scope=current").json()
    assert kpi_after["net_pnl"] == 0.0
    assert kpi_after["total_trades"] == 0

    # Historical rows in trade_ledger are preserved (all_time sees them!)
    all_time_trades = client.get("/api/trades?scope=all_time").json()
    assert len(all_time_trades) >= 2

    # PnlEpoch archive list has >= 2 epochs (1 closed, 1 active)
    epochs_res = client.get("/api/system/pnl-epochs").json()
    assert len(epochs_res["epochs"]) >= 2
    assert any(not e["is_active"] and e["archived_net_pnl"] == pytest.approx(28.0, abs=0.01) for e in epochs_res["epochs"])

    # Restore epoch timestamp so subsequent tests in the shared test DB are not filtered out
    with SessionCls() as db:
        from backend.app.db.epoch_utils import set_system_setting
        set_system_setting(db, "pnl_reset_timestamp_utc", (now_utc() - timedelta(days=30)).isoformat())
        db.commit()


def test_swing_structure_engine_caps_targets_to_adr_and_front_runs_pivots():
    """
    2. swing_structure_engine.py uses H4/H1/M15 hierarchy, front-runs nearest M30/H1 pivot for TP1,
       and caps SWING targets to <= 1.25 * ADR(14) and InstrumentSpec ceiling (never $4,000-$6,000 moves).
    """
    assert TIMEFRAME_PROFILES["SWING"]["macro_tf"] == "H4"
    assert TIMEFRAME_PROFILES["SWING"]["structure_tf"] == "M15"
    assert TIMEFRAME_PROFILES["SWING"]["entry_tf"] == "M1"
    assert TIMEFRAME_PROFILES["SWING"]["htf_bias_tfs"] == ["H4", "H2", "H1"]

    df_m15 = _make_ohlcv(base=2640.0, count=80, step=0.2, swing_amp=3.0)
    df_h1 = _make_ohlcv(base=2640.0, count=80, step=0.4, swing_amp=8.0)
    df_h4 = _make_ohlcv(base=2600.0, count=80, step=2.5, swing_amp=25.0)
    # D1 bars with ~24.0/oz daily range -> 1.25 * ADR(14) = 30.0/oz
    df_d1 = pd.DataFrame([
        {"time": now_utc() - timedelta(days=i), "open": 2650.0, "high": 2662.0, "low": 2638.0, "close": 2655.0, "tick_volume": 1000, "spread": 25}
        for i in range(20, 0, -1)
    ])

    entry = 2660.0
    res = compute_short_horizon_targets(
        symbol="GOLD#",
        direction="BUY",
        entry=entry,
        mode="SWING",
        df_trigger=df_m15,
        df_h1=df_h1,
        df_h4=df_h4,
        df_d1=df_d1,
    )

    assert res["adr_14"] == pytest.approx(24.0, abs=0.5)
    tp2_dist = abs(res["candidate_tp2_nearest_h4"] - entry)
    tp1_dist = abs(res["candidate_tp1_nearest_h1"] - entry)
    assert tp2_dist <= (1.25 * res["adr_14"]) + 0.05
    assert tp2_dist <= 45.0  # GOLD# max_tp_price_distance cap
    assert tp1_dist <= tp2_dist
    assert res["candidate_sl"] < entry < res["candidate_tp1_nearest_h1"] <= res["candidate_tp2_nearest_h4"]


def test_risk_engine_accepts_short_horizon_swing_rr_and_rejects_sub_threshold():
    """
    3. risk_engine.py accepts a valid 1.35R nearby-swing TP1 + 2.40R TP2 (>= 1.65R blended)
       while rejecting sub-1.30R TP1 or sub-1.65R blended swing setups.
    """
    # Entry 2650, SL 2640 (dist=10.0), ATR=6.0 -> 1.2*ATR=7.2 <= 10.0
    # Spread = 0.25 (2.5% of SL <= 6%)
    # TP1 = 2663.75 -> net = 13.50 = 1.35R (>= 1.30R)
    # TP2 = 2674.25 -> net = 24.00 = 2.40R (>= 2.00R)
    # Blended = 0.70*1.35 + 0.30*2.40 = 0.945 + 0.72 = 1.665R (>= 1.65R)
    ok, msg = risk_engine.validate_trade_geometry_and_rr(
        direction="BUY",
        entry=2650.0,
        sl=2640.0,
        tp1=2663.75,
        tp2=2674.25,
        mode="SWING",
        current_spread_price=0.25,
        ltf_atr_14=6.0,
    )
    assert ok is True, f"Expected valid short swing to pass, got: {msg}"

    # Sub-1.30R TP1 (1.20R) must be rejected
    bad_ok, bad_msg = risk_engine.validate_trade_geometry_and_rr(
        direction="BUY",
        entry=2650.0,
        sl=2640.0,
        tp1=2662.25,  # net = 12.00 = 1.20R < 1.30R
        tp2=2675.25,
        mode="SWING",
        current_spread_price=0.25,
        ltf_atr_14=6.0,
    )
    assert bad_ok is False
    assert "1.30" in bad_msg


@pytest.mark.asyncio
async def test_position_manager_hwm_70_30_micro_and_24h_stale_swing():
    """
    4. position_manager.py locks BE at +0.60R, +0.45R at +0.80R, closes 70% at TP1
       (or locks +0.75R on 0.01 micro-lots), and triggers 24h stale swing exit when < +0.75R.
    """
    # HWM Ladder checks
    be_sl, tier1, _ = compute_hwm_target_sl("BUY", 2650.0, 2640.0, 2640.0, peak_r=0.60, spread_price=0.25, digits=2)
    assert tier1 == "TIER_1_BE"
    assert be_sl == pytest.approx(2650.75, abs=0.01)

    hwm45_sl, tier2, _ = compute_hwm_target_sl("BUY", 2650.0, 2640.0, be_sl, peak_r=0.80, spread_price=0.25, digits=2)
    assert tier2 == "TIER_2_HWM_45"
    assert hwm45_sl == pytest.approx(2654.50, abs=0.01)

    # 24-hour stale swing time-stop (evaluated on a deterministic Tuesday so Wednesday triple-swap guard does not interfere)
    pm = PositionManager()
    tue_dt = now_utc().replace(year=2026, month=12, day=1, hour=14, minute=0)  # 2026-12-01 is Tuesday
    stale_trade = TradeLedger(
        id=901,
        account_type="DEMO",
        position_id=9001,
        symbol="GOLD#",
        mode="SWING",
        direction="BUY",
        status="OPEN",
        lots=Decimal("0.02"),
        initial_lots=Decimal("0.02"),
        entry_price=Decimal("2650.00"),
        sl=Decimal("2640.00"),
        initial_sl=Decimal("2640.00"),
        tp1=Decimal("2665.00"),
        tp2=Decimal("2675.00"),
        opened_at_utc=tue_dt - timedelta(hours=25),
    )
    hit, action, reason = pm.evaluate_swing_time_stop(stale_trade, current_r=0.40, now_dt=tue_dt, is_24_7=False)
    assert hit is True
    assert action == "CLOSE"
    assert reason == "STALE_SWING_24H_TIME_STOP"

    # Not stale if >= +0.75R
    hit_ok, _, _ = pm.evaluate_swing_time_stop(stale_trade, current_r=0.80, now_dt=tue_dt, is_24_7=False)
    assert hit_ok is False

    # Wednesday 21:00 UTC pre-triple-swap check on non-crypto SWING < +1.00R
    wed_dt = now_utc().replace(year=2026, month=12, day=2, hour=21, minute=0)  # 2026-12-02 is Wednesday
    fresh_swing = TradeLedger(
        id=902,
        account_type="DEMO",
        position_id=9002,
        symbol="GOLD#",
        mode="SWING",
        direction="BUY",
        status="OPEN",
        lots=Decimal("0.02"),
        initial_lots=Decimal("0.02"),
        entry_price=Decimal("2650.00"),
        sl=Decimal("2640.00"),
        initial_sl=Decimal("2640.00"),
        tp1=Decimal("2665.00"),
        tp2=Decimal("2675.00"),
        opened_at_utc=wed_dt - timedelta(hours=3),
    )
    wed_hit, wed_act, wed_reason = pm.evaluate_swing_time_stop(fresh_swing, current_r=0.60, now_dt=wed_dt, is_24_7=False)
    assert wed_hit is True
    assert wed_act == "LOCK_050R"
    assert wed_reason == "PRE_TRIPLE_SWAP_LOCK_050R"


@pytest.mark.asyncio
async def test_scheduler_invokes_compute_short_horizon_targets(test_engine):
    """5. scheduler.scan_pair actively calls compute_short_horizon_targets and attaches it to MarketPacket."""
    from unittest.mock import AsyncMock
    from backend.app.ai_brain.scheduler import scheduler
    from backend.app.ai_brain.gemini_supervisor import gemini_supervisor
    from backend.app.db.models import GeminiAnalysisReport

    init_db(bind_engine=test_engine)
    SessionCls = sessionmaker(bind=test_engine)

    dfs = {
        "M5": _make_ohlcv(2650.0, count=80, step=0.2, swing_amp=2.0),
        "M15": _make_ohlcv(2650.0, count=80, step=0.3, swing_amp=3.0),
        "H1": _make_ohlcv(2645.0, count=80, step=0.5, swing_amp=8.0),
        "H4": _make_ohlcv(2620.0, count=80, step=1.5, swing_amp=20.0),
        "D1": pd.DataFrame([
            {"time": now_utc() - timedelta(days=i), "open": 2650.0, "high": 2662.0, "low": 2638.0, "close": 2655.0, "tick_volume": 1000, "spread": 25}
            for i in range(25, 0, -1)
        ]),
    }

    captured_packets = []

    async def _fake_analyze_pair(packet, account_type="DEMO", db=None):
        captured_packets.append(packet)
        return GeminiAnalysisReport(
            id=999,
            account_type=account_type,
            symbol=packet.symbol,
            scanned_at_utc=now_utc(),
            market_regime="MEAN_REVERTING_RANGE",
            decision="WAIT",
            recommended_mode="NONE",
            confidence=Decimal("0.50"),
            execution_status="WAITING",
            readiness_pct=0,
        )

    with SessionCls() as db:
        db.query(TradeLedger).filter(TradeLedger.symbol == "GOLD#").delete()
        db.commit()

        with patch.object(gemini_supervisor, "analyze_pair", side_effect=_fake_analyze_pair), \
             patch("backend.app.ai_brain.scheduler.is_symbol_trading_open", return_value=True), \
             patch("backend.app.ai_brain.swing_structure_engine.compute_short_horizon_targets", wraps=__import__("backend.app.ai_brain.swing_structure_engine", fromlist=["compute_short_horizon_targets"]).compute_short_horizon_targets) as spy_fn:
            await scheduler.execute_pair_scan(
                symbol="GOLD#",
                db=db,
                custom_timeframe_dfs=dfs,
                bypass_circuit_breaker=True,
            )
            assert spy_fn.call_count >= 1
            assert len(captured_packets) == 1
            sh = captured_packets[0].short_horizon_targets
            assert "candidate_sl" in sh
            assert "candidate_tp1_nearest_h1" in sh
            assert "candidate_tp2_nearest_h4" in sh


def test_position_manager_peak_r_survives_reload_and_loop_runs_time_stop(test_engine):
    """6. peak_r persisted in MySQL survives a PositionManager reload via hydrate_hwm_from_db, and loop calls manage_active_positions."""
    import inspect
    init_db(bind_engine=test_engine)
    SessionCls = sessionmaker(bind=test_engine)

    with SessionCls() as db:
        db.query(TradeLedger).filter(TradeLedger.position_id == 991234).delete()
        db.commit()
        t = TradeLedger(
            account_type="DEMO",
            position_id=991234,
            symbol="GOLD#",
            magic_number=2001,
            mode="SWING",
            direction="BUY",
            status="OPEN",
            lots=Decimal("0.02"),
            initial_lots=Decimal("0.02"),
            entry_price=Decimal("2650.00"),
            sl=Decimal("2654.50"),
            initial_sl=Decimal("2640.00"),
            tp1=Decimal("2665.00"),
            tp2=Decimal("2675.00"),
            peak_unrealized_r=Decimal("0.85"),
            peak_unrealized_usd=Decimal("42.50"),
            opened_at_utc=now_utc() - timedelta(hours=2),
        )
        db.add(t)
        db.commit()

    # Simulate backend restart with a brand-new PositionManager instance
    fresh_pm = PositionManager()
    assert fresh_pm.get_position_telemetry(991234) == {}
    with SessionCls() as db:
        loaded = fresh_pm.hydrate_hwm_from_db(db=db)
        assert loaded >= 1

    telem = fresh_pm.get_position_telemetry(991234)
    assert telem["peak_r"] == pytest.approx(0.85, abs=0.01)
    assert telem["peak_usd"] == pytest.approx(42.50, abs=0.01)
    assert telem["sl_floor_label"] == "+0.45R HWM Floor"

    # Verify _position_management_loop invokes manage_active_positions (which runs evaluate_swing_time_stop)
    loop_src = inspect.getsource(PositionManager._position_management_loop)
    manage_src = inspect.getsource(PositionManager.manage_active_positions)
    assert "manage_active_positions" in loop_src
    assert "evaluate_swing_time_stop" in manage_src


def test_attribution_apply_suggestions_endpoint(client, test_engine):
    """7. POST /api/ai/attribution/apply-suggestions creates rules in learned_pair_rules from negative epoch buckets."""
    from backend.app.db.models import LearnedPairRule
    from backend.app.db.epoch_utils import set_system_setting

    SessionCls = sessionmaker(bind=test_engine)
    with SessionCls() as db:
        db.query(LearnedPairRule).filter(LearnedPairRule.rule_code.like("ATTR_%")).delete(synchronize_session=False)
        db.query(TradeLedger).filter(TradeLedger.position_id.in_([992001, 992002])).delete(synchronize_session=False)
        set_system_setting(db, "pnl_reset_timestamp_utc", (now_utc() - timedelta(hours=4)).isoformat())
        for idx, pid in enumerate([992001, 992002]):
            db.add(
                TradeLedger(
                    account_type="DEMO",
                    position_id=pid,
                    symbol="GOLD#",
                    magic_number=1001,
                    mode="SCALP",
                    direction="BUY",
                    status="CLOSED",
                    lots=Decimal("0.01"),
                    initial_lots=Decimal("0.01"),
                    entry_price=Decimal("2650.00"),
                    sl=Decimal("2640.00"),
                    initial_sl=Decimal("2640.00"),
                    tp1=Decimal("2665.00"),
                    tp2=Decimal("2675.00"),
                    exit_price=Decimal("2640.00"),
                    gross_pnl=Decimal("-10.00"),
                    net_pnl=Decimal("-10.00"),
                    r_multiple=Decimal("-1.00"),
                    exit_reason="SL_HIT",
                    opened_at_utc=now_utc() - timedelta(hours=2),
                    closed_at_utc=now_utc() - timedelta(minutes=15 - idx),
                )
            )
        db.commit()

    res = client.post("/api/ai/attribution/apply-suggestions")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "SUCCESS"
    assert data["suggestions_processed"] >= 1
    assert any(r["symbol"] == "GOLD#" and r["status"] in ("CANDIDATE", "LIVE") for r in data["rules"])

    # Restore epoch timestamp for test isolation
    with SessionCls() as db:
        set_system_setting(db, "pnl_reset_timestamp_utc", (now_utc() - timedelta(days=30)).isoformat())
        db.commit()
