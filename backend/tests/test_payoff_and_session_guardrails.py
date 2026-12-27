"""Verification Suite for Anti-Clipping Payoff Ladder, HTF Directional Lock,
Pair x Session Compatibility Matrix, Blended R:R, and Immutable initial_sl Telemetry.
"""

from datetime import datetime, timezone
from decimal import Decimal
import io
import csv
import numpy as np
import pandas as pd
import pytest

from backend.app.core.clock_sync import now_utc
from backend.app.core.instruments import check_session_compatibility, SESSION_COMPATIBILITY_MATRIX
from backend.app.core.risk_engine import risk_engine
from backend.app.ai_brain.position_manager import position_manager
from backend.app.ai_brain.swing_structure_engine import (
    evaluate_htf_directional_lock,
    check_htf_counter_trend_gate,
)
from backend.app.db.models import TradeLedger
from backend.app.mt5_bridge.deal_reconciler import compute_immutable_r_multiple
from backend.app.telegram_reports.report_exporter import ReportExporter


def test_auto_rule_exit_blocked_in_expansion_zone():
    """1. AUTO_RULE_EXIT is FORBIDDEN between +0.15R and +0.99R without NEWS or HTF BOS."""
    # Blocked at +0.33R (the exact clipping bottleneck from forensic audit)
    allowed, reason = position_manager.can_auto_rule_exit(0.33)
    assert allowed is False
    assert "BLOCKED_ANTI_CLIPPING" in reason

    # Blocked at +0.15R and +0.99R
    assert position_manager.can_auto_rule_exit(0.15)[0] is False
    assert position_manager.can_auto_rule_exit(0.99)[0] is False

    # Allowed if Tier-1 NEWS shock within 10m
    ok_news, msg_news = position_manager.can_auto_rule_exit(0.45, has_tier1_news_10m=True)
    assert ok_news is True
    assert "NEWS" in msg_news

    # Allowed if confirmed H1/H4 opposing BOS
    ok_bos, msg_bos = position_manager.can_auto_rule_exit(0.60, has_htf_bos_against=True)
    assert ok_bos is True
    assert "BOS" in msg_bos

    # Allowed at >= +1.00R or < +0.15R
    assert position_manager.can_auto_rule_exit(1.00)[0] is True
    assert position_manager.can_auto_rule_exit(0.10)[0] is True


def test_two_stage_payoff_ladder_and_runner_trail():
    """2. Verify +1.0R BE lock math, 60% scale-out snapping, and 40% LTF swing trail."""
    # Runner swing pivot trail (+/- 0.15 * ATR)
    buy_trail = position_manager.compute_runner_trail_sl(
        is_buy=True, swing_pivot=3620.00, atr_val=10.0, digits=2
    )
    assert buy_trail == 3618.50  # 3620.00 - 0.15 * 10.0

    sell_trail = position_manager.compute_runner_trail_sl(
        is_buy=False, swing_pivot=1.10500, atr_val=0.00200, digits=5
    )
    assert sell_trail == 1.10530  # 1.10500 + 0.15 * 0.00200

    # Verify 60% volume snap math
    vol_step = 0.01
    pos_vol = 0.10
    target_close = round(round((pos_vol * 0.60) / vol_step) * vol_step, 2)
    assert target_close == 0.06
    assert round(pos_vol - target_close, 2) == 0.04


def test_htf_directional_lock_blocks_gold_counter_trend_shorts():
    """3. swing_structure_engine blocks GOLD# SELL entries when close > H1_EMA50 / bullish HH+HL."""
    # Construct a clear bullish uptrend (3540 -> 3665) with HH + HL
    n = 80
    times = pd.date_range("2026-11-24", periods=n, freq="h", tz="UTC")
    base = np.linspace(3540.0, 3665.0, n)
    # Add clean wave oscillation so swing_highs & swing_lows form clear HH + HL
    wave = np.sin(np.linspace(0, 6 * np.pi, n)) * 8.0
    close = base + wave
    df_bull = pd.DataFrame({
        "time": times,
        "open": close - 1.5,
        "high": close + 3.0,
        "low": close - 3.0,
        "close": close,
        "tick_volume": np.full(n, 500),
    })

    res = evaluate_htf_directional_lock(df_bull, mode="SCALP")
    assert res["htf_bias"] == "ONLY_BUY"
    assert res["structure"] == "HH_HL"
    assert res["close"] > res["ema50"]

    # Counter-trend SELL on GOLD# MUST be blocked
    ok_sell, msg_sell = check_htf_counter_trend_gate("GOLD#", "SELL", res["htf_bias"])
    assert ok_sell is False
    assert "BLOCK_HTF_COUNTER_TREND" in msg_sell

    # Trend-aligned BUY on GOLD# is allowed
    ok_buy, _ = check_htf_counter_trend_gate("GOLD#", "BUY", res["htf_bias"])
    assert ok_buy is True

    # Divergent structure (e.g., flat/choppy where close vs EMA50 diverges) -> NEUTRAL_WAIT blocks both
    ok_neu, msg_neu = check_htf_counter_trend_gate("GOLD#", "SELL", "NEUTRAL_WAIT")
    assert ok_neu is False
    assert "NEUTRAL_WAIT" in msg_neu


def test_session_compatibility_matrix_blocks_toxic_windows():
    """4. SESSION_COMPATIBILITY_MATRIX blocks Asian GOLD#, US Data GBP, Post-Pit OILCash#, and Friday SWING."""
    # GOLD# blocked in Asian session (03:00 UTC / 08:30 IST)
    asian_dt = datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc)
    g_asian = check_session_compatibility("GOLD#", mode="SCALP", ref_time_utc=asian_dt)
    assert g_asian["allowed"] is False
    assert "ASIAN GOLD BLOCK" in g_asian["status_label"]

    # GOLD# allowed in London/NY window (10:00 UTC / 15:30 IST)
    ldn_dt = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
    g_ldn = check_session_compatibility("GOLD#", mode="SCALP", ref_time_utc=ldn_dt)
    assert g_ldn["allowed"] is True

    # GBPUSD# & GBPJPY# paused during US Data Spike Window (12:30 UTC / 18:00 IST)
    us_data_dt = datetime(2026, 11, 25, 12, 30, tzinfo=timezone.utc)
    gbp_us = check_session_compatibility("GBPUSD#", mode="SCALP", ref_time_utc=us_data_dt)
    assert gbp_us["allowed"] is False
    assert "US DATA WINDOW" in gbp_us["status_label"]
    assert gbp_us["min_atr_mult"] >= 1.35

    gbpjpy_us = check_session_compatibility("GBPJPY#", mode="SCALP", ref_time_utc=us_data_dt)
    assert gbpjpy_us["allowed"] is False

    # OILCash# blocked after 15:30 UTC (16:30 UTC / 22:00 IST)
    oil_late_dt = datetime(2026, 11, 25, 16, 30, tzinfo=timezone.utc)
    oil_late = check_session_compatibility("OILCash#", mode="SCALP", ref_time_utc=oil_late_dt)
    assert oil_late["allowed"] is False
    assert "POST-PIT CLOSE" in oil_late["status_label"]

    # BRENTCash# trades the same hours as OILCash#
    brent = check_session_compatibility("BRENTCash#", mode="SCALP", ref_time_utc=ldn_dt)
    assert brent["allowed"] is True
    assert check_session_compatibility("BRENTCash#", mode="SCALP", ref_time_utc=oil_late_dt)["allowed"] is False
    assert (
        SESSION_COMPATIBILITY_MATRIX["BRENTCash#"]["allowed_windows_utc"]
        == SESSION_COMPATIBILITY_MATRIX["OILCash#"]["allowed_windows_utc"]
    )

    # Friday Weekend Gap Guard after 18:30 UTC for non-crypto SWING
    fri_late_dt = datetime(2026, 11, 27, 18, 45, tzinfo=timezone.utc)  # Friday 18:45 UTC
    fri_swing = check_session_compatibility("EURUSD#", mode="SWING", ref_time_utc=fri_late_dt)
    assert fri_swing["allowed"] is False
    assert "FRIDAY GAP GUARD" in fri_swing["status_label"]


def test_blended_rr_validation_in_risk_engine():
    """Verify TP1 >= 1.25R/1.45R, TP2 >= 2.20R/3.00R, and Blended >= 1.65R/2.10R."""
    # Valid SCALP: SL=1.5, TP1=2.0 (+1.33R >= 1.25R), TP2=3.5 (+2.33R >= 2.20R) -> Blended = 0.6*1.32 + 0.4*2.32 = 1.72R >= 1.65R
    ok, msg = risk_engine.validate_trade_geometry_and_rr(
        direction="BUY",
        entry=100.0,
        sl=98.5,
        tp1=102.0,
        tp2=103.5,
        mode="SCALP",
        current_spread_price=0.02,
        ltf_atr_14=1.0,
    )
    assert ok is True, msg

    # TP2 alone does NOT block if TP1 >= floor and Blended >= floor (1.32*0.7 + 1.65*0.3 = 1.42R >= 1.20R)
    ok_shallow_tp2, msg_shallow_tp2 = risk_engine.validate_trade_geometry_and_rr(
        direction="BUY",
        entry=100.0,
        sl=98.5,
        tp1=102.0,
        tp2=102.5,
        mode="SCALP",
        current_spread_price=0.02,
        ltf_atr_14=1.0,
    )
    assert ok_shallow_tp2 is True, msg_shallow_tp2

    # Reject SWING when Blended < 1.50R (TP1=1.33R >= 1.30R, TP2=1.45R -> Blended=1.37R < 1.50R)
    ok_bad_blended, msg_bad_blended = risk_engine.validate_trade_geometry_and_rr(
        direction="BUY",
        entry=100.0,
        sl=98.5,
        tp1=102.02,
        tp2=102.20,
        mode="SWING",
        current_spread_price=0.02,
        ltf_atr_14=1.0,
    )
    assert ok_bad_blended is False
    assert "Blended Expectancy R:R" in msg_bad_blended


def test_immutable_initial_sl_r_multiple_and_export_digits(db_session):
    """5. report_exporter & deal_reconciler compute R:R from immutable initial_sl even after SL moves to BE."""
    db_session.query(TradeLedger).filter(TradeLedger.position_id == 888001).delete(synchronize_session=False)
    db_session.commit()

    # Simulate GOLD# trade: Entry 3600.00, initial_sl 3590.00 (10.00 risk -> $50 on 0.05 lots),
    # SL moved to breakeven+ at 3601.00, closed at 3605.20 (+$26.00 net PnL = +0.52R, NOT +5.20R!)
    t = TradeLedger(
        account_type="DEMO",
        position_id=888001,
        order_ticket=888001,
        symbol="GOLD#",
        magic_number=1001,
        mode="SCALP",
        direction="BUY",
        status="CLOSED",
        lots=Decimal("0.05"),
        initial_lots=Decimal("0.05"),
        entry_price=Decimal("3600.00"),
        sl=Decimal("3601.00"),          # Modified BE+ SL
        initial_sl=Decimal("3590.00"),  # Immutable initial SL (dist = 10.00)
        tp1=Decimal("3615.00"),
        tp2=Decimal("3625.00"),
        exit_price=Decimal("3605.20"),
        gross_pnl=Decimal("26.00"),
        commission=Decimal("0.00"),
        swap=Decimal("0.00"),
        net_pnl=Decimal("26.00"),
        exit_reason="TRAIL_SL",
        opened_at_utc=now_utc(),
        closed_at_utc=now_utc(),
    )
    db_session.add(t)
    db_session.commit()

    r_mult = compute_immutable_r_multiple(t, total_net_usd=26.00, exit_price=3605.20, db=db_session)
    assert float(r_mult) == pytest.approx(0.52, abs=0.05)

    # Verify CSV export formats GOLD# to 2 decimals and uses immutable initial_sl R-multiple (0.52)
    exporter = ReportExporter()
    csv_bytes = exporter.generate_csv_report(account_type="DEMO", session=db_session)
    rows = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8"))))
    gold_rows = [r for r in rows if len(r) > 2 and r[2] == "888001"]
    assert len(gold_rows) == 1
    row = gold_rows[0]
    assert row[8] == "3600.00"   # Entry formatted to 2 digits
    assert row[9] == "3605.20"   # Exit formatted to 2 digits
    assert float(row[16]) == pytest.approx(0.52, abs=0.05)  # Not distorted 7.22R-11.61R!

