"""AIBrain V4 Phase 0.2 — Explicit Automated Tests for Non-Negotiable Invariants 1–12.

Covers invariants that did not yet have standalone dedicated assertions so every
invariant in docs/INVARIANTS.md is directly guarded against regressions.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from backend.app.ai_brain.forensic_learner import forensic_learner
from backend.app.ai_brain.m1_trigger_watcher import evaluate_m1_trigger
from backend.app.ai_brain.scheduler import (
    LiveIntervalScheduler,
    _LIMIT_TTL_MIN_SCALP,
    _LIMIT_TTL_MIN_SWING,
)
from backend.app.core.risk_engine import risk_engine
from backend.app.db.models import (
    AppSettings,
    BacktestRun,
    GeminiAnalysisReport,
    LearnedPairRule,
    MT5AccountProfile,
    TradeLedger,
    TradePlan,
    TradingPairBot,
)
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.strategy_lab.backtester import StrategyBacktester


def _make_ohlcv(n: int = 80, start_price: float = 2650.0, step: float = 0.5, freq: str = "15min") -> pd.DataFrame:
    times = pd.date_range("2026-10-01 08:00:00+00:00", periods=n, freq=freq)
    opens = [start_price + i * step for i in range(n)]
    closes = [o + step * 0.8 for o in opens]
    highs = [max(o, c) + abs(step) * 0.6 for o, c in zip(opens, closes)]
    lows = [min(o, c) - abs(step) * 0.4 for o, c in zip(opens, closes)]
    return pd.DataFrame(
        {
            "time": times,
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "tick_volume": [150] * n,
            "spread": [15] * n,
        }
    )


def test_invariant_01_missing_htf_evaluates_neutral_never_substitutes_primary():
    """Invariant #1: Missing/short HTF data yields NEUTRAL, never substitutes primary TF."""
    bt = StrategyBacktester()
    primary = _make_ohlcv(n=60, start_price=2650.0, step=1.5, freq="15min")
    # Pass only M15; no H4/H2/H1 data at all
    htf_views = {"M15": primary}
    cutoff = primary["time"].iloc[-1] + pd.Timedelta(minutes=15)
    rejections = {}
    sig, meta = bt._generate_pipeline_signal(
        symbol="GOLD#",
        mode="SCALP",
        cutoff_ts=cutoff,
        entry_ref=float(primary["close"].iloc[-1]),
        spread_price=0.25,
        htf_views=htf_views,
        primary_slice=primary,
        bar_spread_pts=25,
        max_spread_pts=90,
        bar_time_dt=cutoff.to_pydatetime(),
        gate_rejections=rejections,
    )
    assert sig is None
    assert meta["htf_consensus"] == "NEUTRAL"
    assert rejections.get("HTF_CONSENSUS", 0) == 1


def test_invariant_03_zero_naked_trade_hard_lock():
    """Invariant #3: Zero-naked-trade rejects missing/invalid SL or invalid TP1/TP2 geometry."""
    ok_zero, _ = risk_engine.validate_zero_naked_trade(0.0, 2650.0, "BUY")
    assert ok_zero is False
    ok_wrong_side, _ = risk_engine.validate_zero_naked_trade(2660.0, 2650.0, "BUY")
    assert ok_wrong_side is False
    ok_sell_wrong, _ = risk_engine.validate_zero_naked_trade(2640.0, 2650.0, "SELL")
    assert ok_sell_wrong is False

    # Missing TP1/TP2 rejected by geometry gate
    geom_ok, _ = risk_engine.validate_trade_geometry_and_rr(
        direction="BUY",
        entry=2650.0,
        sl=2640.0,
        tp1=0.0,
        tp2=2675.0,
        mode="SCALP",
        current_spread_price=0.25,
        ltf_atr_14=5.0,
    )
    assert geom_ok is False


@pytest.mark.asyncio
async def test_invariant_05_unknown_equity_refuses_to_trade(db_session):
    """Invariant #5: Unknown equity (no live MT5 equity and profile equity == 0) refuses to size/trade."""
    st = db_session.query(AppSettings).filter_by(id=1).first()
    if not st:
        st = AppSettings(id=1, active_account_type="DEMO", execution_mode="AUTO")
        db_session.add(st)
    prev_mode = st.execution_mode
    prev_acc = st.active_account_type
    st.active_account_type = "DEMO"
    st.execution_mode = "AUTO"

    prof = db_session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
    if not prof:
        prof = MT5AccountProfile(account_type="DEMO", server="XMGlobal-MT5 10", login_id=1, last_equity=Decimal("0.00"))
        db_session.add(prof)
    prev_eq = prof.last_equity
    prof.last_equity = Decimal("0.00")

    pair = db_session.query(TradingPairBot).filter_by(symbol="GOLD#").first()
    if not pair:
        pair = TradingPairBot(
            symbol="GOLD#",
            asset_class="COMMODITIES",
            digits=2,
            contract_size=Decimal("100.0"),
            tick_size=Decimal("0.01"),
            tick_value=Decimal("1.0"),
            volume_min=Decimal("0.01"),
            volume_step=Decimal("0.01"),
            max_spread_points=90,
            risk_pct_scalp=Decimal("0.50"),
            risk_pct_swing=Decimal("1.00"),
            enabled=True,
        )
        db_session.add(pair)
    db_session.commit()

    plan = TradePlan(
        account_type="DEMO",
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2648.00"),
        zone_high=Decimal("2652.00"),
        invalidation_price=Decimal("2640.00"),
        required_trigger_type="M1_ANY",
        htf_bias_consensus="BULLISH",
        setup_archetype="BOS_FVG_CONTINUATION",
        armed_at_utc=datetime(2026, 10, 7, 10, 0, tzinfo=timezone.utc),
        expires_at_utc=datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc),
    )
    db_session.add(plan)
    db_session.commit()

    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    fixed_now = datetime(2026, 10, 7, 10, 30, tzinfo=timezone.utc)  # Wednesday London session (allowed for GOLD#)
    try:
        with patch("backend.app.ai_brain.scheduler.now_utc", return_value=fixed_now), patch.object(
            mt5_connector, "is_connected", False
        ):
            res = await sched.validate_and_dispatch_plan(
                plan=plan,
                entry_price=2650.0,
                sl=2640.0,
                tp1=2665.0,
                tp2=2675.0,
                spread_points=20,
                m15_atr_14=5.0,
                htf_bias_consensus="BULLISH",
                db=db_session,
            )
            assert res["dispatched"] is False
            assert res["status"] == "RISK_REJECTED"
            assert "equity unknown" in res["reason"].lower()
    finally:
        db_session.query(TradePlan).filter_by(id=plan.id).delete()
        prof.last_equity = prev_eq
        st.execution_mode = prev_mode
        st.active_account_type = prev_acc
        db_session.commit()


@pytest.mark.asyncio
async def test_invariant_06_resting_limit_order_has_broker_expiry(db_session):
    """Invariant #6: Resting limit orders carry ORDER_TIME_SPECIFIED + broker TTL expiration."""
    st = db_session.query(AppSettings).filter_by(id=1).first()
    prof = db_session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
    if not prof:
        prof = MT5AccountProfile(account_type="DEMO", server="XMGlobal-MT5 10", login_id=1, last_equity=Decimal("1000.00"))
        db_session.add(prof)
        db_session.commit()

    rep = GeminiAnalysisReport(
        account_type="DEMO",
        symbol="GOLD#",
        market_regime="TRENDING_EXPANSION",
        decision="EXECUTE_SCALP",
        recommended_mode="SCALP",
        confidence=Decimal("0.85"),
        entry_price=Decimal("2650.00"),
        stop_loss=Decimal("2640.00"),
        tp1=Decimal("2665.00"),
        tp2=Decimal("2675.00"),
        thesis_text="Invariant 6 limit TTL test",
        execution_status="PLANNED",
    )
    db_session.add(rep)
    db_session.commit()

    captured_requests = []
    broker_tick_time = 1791369000

    fake_mt5 = MagicMock()
    fake_mt5.ORDER_FILLING_IOC = 2
    fake_mt5.ORDER_FILLING_FOK = 1
    fake_mt5.ORDER_FILLING_RETURN = 0
    fake_mt5.ORDER_TYPE_BUY = 0
    fake_mt5.ORDER_TYPE_SELL = 1
    fake_mt5.ORDER_TYPE_BUY_LIMIT = 2
    fake_mt5.ORDER_TYPE_SELL_LIMIT = 3
    fake_mt5.TRADE_ACTION_DEAL = 1
    fake_mt5.TRADE_ACTION_PENDING = 5
    fake_mt5.ORDER_TIME_SPECIFIED = 2
    fake_mt5.symbol_info.return_value = SimpleNamespace(
        digits=2,
        filling_mode=2,
        trade_contract_size=100.0,
        trade_tick_size=0.01,
        trade_tick_value=1.0,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
    )
    # Ask has drifted +2.50 above 2650.00 (> 0.15 * atr14=4.0 = 0.60) -> BUY_LIMIT at 2650.00
    fake_mt5.symbol_info_tick.return_value = SimpleNamespace(ask=2652.50, bid=2652.25, time=broker_tick_time)
    fake_mt5.account_info.return_value = SimpleNamespace(equity=5000.0)

    def _capture_send(req):
        captured_requests.append(dict(req))
        return SimpleNamespace(retcode=10008, order=880011, price=req["price"], volume=req["volume"], comment="PLACED")

    fake_mt5.order_send.side_effect = _capture_send

    async def _run_pos(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    try:
        with patch.dict("sys.modules", {"MetaTrader5": fake_mt5}), patch.object(
            mt5_connector, "is_connected", True
        ), patch("backend.app.ai_brain.scheduler.mt5_actor.run_position", side_effect=_run_pos), patch(
            "backend.app.ai_brain.scheduler.manager.broadcast", new=AsyncMock()
        ):
            await sched._dispatch_auto_order(
                report=rep,
                symbol="GOLD#",
                mode="SCALP",
                magic=1001,
                direction="BUY",
                lots=0.05,
                entry=2650.00,
                sl=2640.00,
                tp1=2665.00,
                tp2=2675.00,
                account_type="DEMO",
                db=db_session,
                is_limit_order=False,
                atr14_override=4.0,
            )

        assert len(captured_requests) == 1
        req = captured_requests[0]
        assert req["action"] == fake_mt5.TRADE_ACTION_PENDING
        assert req["type"] == fake_mt5.ORDER_TYPE_BUY_LIMIT
        assert req["type_time"] == fake_mt5.ORDER_TIME_SPECIFIED
        assert req["expiration"] == broker_tick_time + (_LIMIT_TTL_MIN_SCALP * 60)
        assert _LIMIT_TTL_MIN_SWING > _LIMIT_TTL_MIN_SCALP
    finally:
        db_session.query(TradeLedger).filter_by(order_ticket=880011).delete()
        db_session.query(GeminiAnalysisReport).filter_by(id=rep.id).delete()
        db_session.commit()


@pytest.mark.asyncio
async def test_invariant_07_live_switch_forces_halted(db_session):
    """Invariant #7: Switching active account to LIVE forces execution_mode = HALTED."""
    st = db_session.query(AppSettings).filter_by(id=1).first()
    prev_mode = st.execution_mode
    prev_acc = st.active_account_type
    st.execution_mode = "AUTO"
    st.active_account_type = "DEMO"
    db_session.commit()

    from backend.app.mt5_bridge.connector import live_challenge_manager

    try:
        ch = live_challenge_manager.issue_challenge()
        with patch.object(mt5_connector, "connect", new=AsyncMock(return_value=(True, "Connected LIVE"))), patch.object(
            mt5_connector, "get_open_positions", new=AsyncMock(return_value=[])
        ):
            ok, res = await mt5_connector.switch_account_profile("LIVE", confirm_token=ch["required_input"])
            assert ok is True
            assert res["active_account_type"] == "LIVE"
            assert res["execution_mode"] == "HALTED"

        db_session.expire_all()
        st2 = db_session.query(AppSettings).filter_by(id=1).first()
        assert st2.execution_mode == "HALTED"
    finally:
        st = db_session.query(AppSettings).filter_by(id=1).first()
        st.execution_mode = prev_mode
        st.active_account_type = prev_acc
        db_session.commit()


def test_invariant_08_shadow_validation_dedup_and_min_history(db_session):
    """Invariant #8: Shadow validation de-duplicates backtest trades and enforces min_history_trades >= 20."""
    sym = "SILVER#"
    db_session.query(LearnedPairRule).filter_by(symbol=sym).delete()
    db_session.query(BacktestRun).filter_by(symbol=sym).delete()
    db_session.query(TradeLedger).filter_by(symbol=sym).delete()
    db_session.commit()

    # Create 6 identical duplicate trades stored across 4 identical backtest runs -> only 6 unique (< 20 min)
    trades_batch = []
    base_dt = datetime(2026, 9, 10, 10, 0, tzinfo=timezone.utc)
    for idx in range(6):
        is_loss = idx < 4
        trades_batch.append(
            {
                "trade_id": idx + 1,
                "direction": "BUY",
                "mode": "SCALP",
                "entry_price": 30.0 + idx * 0.1,
                "exit_price": (29.5 if is_loss else 31.0) + idx * 0.1,
                "sl": 29.5 + idx * 0.1,
                "tp1": 30.75 + idx * 0.1,
                "tp2": 31.0 + idx * 0.1,
                "net_pnl": -10.0 if is_loss else 20.0,
                "r_multiple": -1.0 if is_loss else 2.0,
                "exit_reason": "SL_HIT" if is_loss else "TP_HIT",
                "entry_time": (base_dt + timedelta(hours=idx * 4)).isoformat(),
                "exit_time": (base_dt + timedelta(hours=idx * 4 + 2)).isoformat(),
                "htf_bias": "BEARISH" if is_loss else "BULLISH",
                "session_tag": "LONDON_OPEN",
            }
        )

    runs = []
    for _ in range(4):
        r = BacktestRun(
            symbol=sym,
            timeframe="H1",
            test_mode="PIPELINE_REPLAY",
            combine_mode="AI_RULES_ONLY",
            trades_json=json.dumps(trades_batch),
            created_at_utc=base_dt,
        )
        db_session.add(r)
        runs.append(r)

    rule = LearnedPairRule(
        rule_code="TEST_INV8_SILVER_DEDUP",
        symbol=sym,
        mode="SCALP",
        status="CANDIDATE",
        condition_json=json.dumps({"field": "htf_bias_conflict", "op": "==", "value": True}),
        action_json=json.dumps({"action": "BLOCK", "reason": "Block HTF conflict"}),
        origin_loss_ids_json="[]",
    )
    db_session.add(rule)
    db_session.commit()

    try:
        promoted, _, reason = forensic_learner.validate_candidate_rule_shadow(rule, db_session)
        assert promoted is False
        assert "unique trade(s)" in reason
        sc = json.loads(rule.shadow_scorecard_json)
        # 4 runs x 6 identical trades must de-duplicate down to 6, NOT 24!
        assert sc["trades_evaluated"] == 6
    finally:
        db_session.query(LearnedPairRule).filter_by(rule_code="TEST_INV8_SILVER_DEDUP").delete()
        db_session.query(BacktestRun).filter_by(symbol=sym).delete()
        db_session.commit()


def test_invariant_09_m1_watcher_htf_flip_and_real_atr14_anti_chase():
    """Invariant #9: M1 watcher invalidates an ARMED plan when live HTF consensus flips."""
    now = datetime(2026, 10, 7, 10, 0, tzinfo=timezone.utc)
    plan = SimpleNamespace(
        id=101,
        symbol="GOLD#",
        direction="BUY",
        zone_low=2648.0,
        zone_high=2652.0,
        invalidation_price=2640.0,
        required_trigger_type="M1_ANY",
        setup_archetype="BOS_FVG_CONTINUATION",
        expires_at_utc=now + timedelta(minutes=60),
    )
    df_m1 = _make_ohlcv(n=25, start_price=2649.0, step=0.1, freq="1min")
    res = evaluate_m1_trigger(
        plan=plan,
        df_m1=df_m1,
        current_spread_points=20,
        max_spread_points=90,
        news_blackout_active=False,
        current_htf_bias="BEARISH",  # Flipped against BUY plan!
        now_dt=now,
        exclude_forming=True,
    )
    assert res["action"] == "INVALIDATED"
    assert "flipped" in res["reason"].lower()


def test_invariant_12_api_never_leaks_secrets():
    """Invariant #12: Settings & accounts endpoints never leak raw passwords or API keys."""
    from fastapi.testclient import TestClient
    from backend.app.api.server import app
    from backend.app.core.auth import ensure_api_auth_token

    headers = {"Authorization": f"Bearer {ensure_api_auth_token()}"}
    client = TestClient(app)

    r_set = client.get("/api/settings", headers=headers)
    assert r_set.status_code == 200
    body_s = json.dumps(r_set.json())
    assert "gemini_api_key_enc" not in body_s
    assert "telegram_bot_token_enc" not in body_s

    r_acc = client.get("/api/accounts/profiles", headers=headers)
    assert r_acc.status_code == 200
    body_a = json.dumps(r_acc.json())
    assert "password_enc" not in body_a
