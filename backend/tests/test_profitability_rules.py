"""Rules added after the 16-21 Dec 2026 losing streak: trend filter, H1 swing stops, scalp/swing rotation, re-entry guard."""

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from backend.app.ai_brain import swing_structure_engine as engine
from backend.app.ai_brain.reentry_guard import evaluate_reentry
from backend.app.ai_brain.scheduler import scheduler
from backend.app.ai_brain.strategy_arbiter import SignalCandidate, strategy_arbiter
from backend.app.strategy_lab.indicators import atr

NOW = datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc)


def _bars(closes, freq="1h", start="2026-12-01", rng=1.0):
    c = np.asarray(closes, dtype=float)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({
        "time": pd.date_range(start, periods=len(c), freq=freq, tz="UTC"),
        "open": o, "high": np.maximum(o, c) + rng / 2, "low": np.minimum(o, c) - rng / 2, "close": c,
        "tick_volume": 100, "spread": 10,
    })


def _wave(n, drift, amp=6.0, base=2000.0):
    i = np.arange(n)
    return base + drift * i + amp * np.sin(i / 3.0)


# --- trend filter -----------------------------------------------------------------------------------------------

def test_h1_structure_reports_break_direction_and_chop():
    up = engine.compute_h1_structure_state(_bars(_wave(120, 1.5)), exclude_forming=False)
    assert up["bos_direction"] == "BULLISH" and up["last_bull_bos_utc"] and not up["is_chop"]

    flat = engine.compute_h1_structure_state(_bars(2000 + np.tile([0.0, 1.0], 60)), exclude_forming=False)
    assert flat["is_chop"]


def test_opposite_h1_break_turns_a_directional_consensus_neutral(monkeypatch):
    h1, h4 = _bars(_wave(120, 1.5)), _bars(_wave(120, 5.0), freq="4h")
    base = engine.compute_htf_bias_consensus(df_h4=h4, df_h2=None, df_h1=h1, exclude_forming=False, symbol="GOLD#")
    assert base["consensus"] == "BULLISH"

    monkeypatch.setattr(
        engine, "compute_h1_structure_state",
        lambda *a, **k: {"bos_direction": "BEARISH", "efficiency_ratio": 0.6, "is_chop": False},
    )
    broken = engine.compute_htf_bias_consensus(df_h4=h4, df_h2=None, df_h1=h1, exclude_forming=False, symbol="GOLD#")
    assert broken["consensus"] == "NEUTRAL" and broken["trend_direction"] == "BULLISH"


def test_chop_blocks_swing_only():
    cons = {"consensus": "BULLISH", "h1_structure": {"is_chop": True}}
    assert engine.consensus_for_mode(cons, "SWING") == "NEUTRAL"
    assert engine.consensus_for_mode(cons, "SCALP") == "BULLISH"


# --- swing geometry ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("direction,sign", [("BUY", 1), ("SELL", -1)])
def test_swing_stop_uses_h1_structure_and_atr_floor(direction, sign):
    h1 = _bars(_wave(120, 1.5 * sign), rng=4.0)
    m15 = _bars(_wave(140, 0.4 * sign, amp=2.0, base=float(h1["close"].iloc[-1])), freq="15min")
    d1 = _bars(_wave(40, 5.0 * sign, amp=20.0), freq="1D", rng=80.0)
    entry = float(m15["close"].iloc[-1])
    out = engine.compute_short_horizon_targets(
        symbol="GOLD#", direction=direction, entry=entry, mode="SWING",
        df_m15=m15, df_trigger=m15, df_h1=h1, df_h4=None, df_d1=d1, exclude_forming=False, spread_price=0.2,
    )
    atr_h1 = float(atr(h1, 14).iloc[-1])
    assert out["structure_tf"] == "H1" and out["mode"] == "SWING" and out["direction"] == direction
    assert sign * (entry - out["candidate_sl"]) >= engine.SWING_H1_ATR_SL_FLOOR_MULT * atr_h1 - 0.02


# --- structure targets really reach the arbiter (key names used to differ) --------------------------------------

def _cand(**kw):
    base = dict(symbol="GOLD#", mode="SWING", direction="BUY", source="GEMINI_PLAN", entry=2000.0, sl=1998.0,
                tp1=2004.0, tp2=2008.0, bar_time=NOW.isoformat())
    return SignalCandidate(**{**base, **kw})


def _targets(**kw):
    return {"valid_target": True, "candidate_sl": 1990.0, "candidate_tp1": 2015.0, "candidate_tp2": 2025.0,
            "mode": "SWING", "direction": "BUY", **kw}


def test_engine_targets_override_model_prices():
    c, _ = strategy_arbiter.apply_target_precedence(_cand(), _targets())
    assert (c.sl, c.tp1, c.tp2, c.target_source) == (1990.0, 2015.0, 2025.0, "M15_STRUCTURE")


def test_targets_of_another_mode_or_direction_are_never_applied():
    for other in ({"mode": "SCALP"}, {"direction": "SELL"}):
        c, _ = strategy_arbiter.apply_target_precedence(_cand(), _targets(**other))
        assert c.sl == 1998.0 and c.target_source == "CANDIDATE_FALLBACK"


def test_too_tight_stop_is_widened_when_structure_targets_are_invalid():
    c, _ = strategy_arbiter.apply_target_precedence(_cand(), _targets(valid_target=False))
    assert c.sl == 1990.0 and c.tp1 == 2004.0  # R:R gate then decides; lots are sized from the final stop
    c, _ = strategy_arbiter.apply_target_precedence(_cand(sl=1985.0), _targets(valid_target=False))
    assert c.sl == 1985.0


def test_arbiter_measures_each_candidate_against_its_own_targets():
    seen = []

    def targets_for(c):
        seen.append((c.mode, c.direction))
        return _targets(mode=c.mode, direction=c.direction)

    strategy_arbiter.arbitrate([_cand(), _cand(mode="SCALP")], htf_consensus="BULLISH", short_horizon_targets=targets_for)
    assert seen == [("SWING", "BUY"), ("SCALP", "BUY")]


# --- scalp and swing both get scanned ---------------------------------------------------------------------------

def test_scan_mode_alternates_when_both_horizons_are_tradeable():
    cons = {"consensus": "BULLISH", "h1_structure": {"is_chop": False}}
    ok = {"SWING": {"valid_target": True}, "SCALP": {"valid_target": True}}
    picks = [
        scheduler.select_scan_mode(["SWING", "SCALP"], cons, ok, {}, NOW + timedelta(minutes=15 * i)) for i in range(4)
    ]
    assert sorted(picks[:2]) == ["SCALP", "SWING"] and picks[:2] == picks[2:]


def test_scan_mode_prefers_the_only_tradeable_horizon():
    trend = {"consensus": "BULLISH", "h1_structure": {"is_chop": False}}
    chop = {"consensus": "BULLISH", "h1_structure": {"is_chop": True}}
    both = {"SWING": {"valid_target": True}, "SCALP": {"valid_target": True}}
    no_swing = {**both, "SWING": {"valid_target": False}}
    for i in range(2):
        t = NOW + timedelta(minutes=15 * i)
        assert scheduler.select_scan_mode(["SWING", "SCALP"], chop, both, {}, t) == "SCALP"
        assert scheduler.select_scan_mode(["SWING", "SCALP"], trend, no_swing, {}, t) == "SCALP"
        assert scheduler.select_scan_mode(["SWING"], trend, both, {}, t) == "SWING"
        assert scheduler.select_scan_mode(["SWING", "SCALP"], trend, both, {"scalp_signal": {"signal": "BUY"}}, t) == "SCALP"


# --- re-entry guard ---------------------------------------------------------------------------------------------

def test_reentry_needs_a_fresh_break_of_structure():
    loss = NOW - timedelta(hours=5)
    stale = {"last_bull_bos_utc": (loss - timedelta(hours=1)).isoformat()}
    fresh = {"last_bull_bos_utc": (loss + timedelta(hours=2)).isoformat()}
    assert evaluate_reentry([("BUY", loss)], "BUY", stale, NOW)[0] is False
    assert evaluate_reentry([("BUY", loss)], "BUY", fresh, NOW)[0] is True
    assert evaluate_reentry([("BUY", loss)], "SELL", stale, NOW)[0] is True
    assert evaluate_reentry([("BUY", NOW - timedelta(hours=25))], "BUY", stale, NOW)[0] is True
    assert evaluate_reentry([("BUY", loss)], "BUY", None, NOW)[0] is True


def test_two_losses_end_the_day_for_a_pair():
    losses = [("BUY", NOW - timedelta(hours=3)), ("SELL", NOW - timedelta(hours=1))]
    ok, msg = evaluate_reentry(losses, "BUY", None, NOW)
    assert not ok and "REENTRY_DAILY_LOSS_CAP" in msg
    assert evaluate_reentry(losses, "BUY", None, NOW + timedelta(days=1))[0] is True


# --- records ----------------------------------------------------------------------------------------------------

def test_spool_replay_keeps_the_broker_close_time(tmp_path, db_session):
    from backend.app.core.watchdog import WatchdogService
    from backend.app.db.models import TradeLedger

    closed = datetime(2026, 12, 16, 4, 0, 51, tzinfo=timezone.utc)
    wd = WatchdogService(spool_file=tmp_path / "spool.jsonl")
    wd.spool_closed_deal({"position_id": 987650001, "symbol": "GOLD#", "exit_price": 2000.0, "closed_at_utc": closed.isoformat()})
    assert wd.replay_spool_into_db(db_session) == 1
    row = db_session.query(TradeLedger).filter_by(position_id=987650001).one()
    try:
        assert row.closed_at_utc.replace(tzinfo=timezone.utc) == closed
    finally:
        db_session.delete(row)
        db_session.commit()


def test_prompt_lists_only_rules_the_gate_can_enforce():
    from backend.app.ai_brain.rule_engine import is_enforceable

    assert is_enforceable('{"field": "adr_used_pct", "op": ">=", "value": 85}')
    assert not is_enforceable('{"indicator": "liquidity_sweep", "filter_action": "BLOCK_BUY"}')
    assert not is_enforceable(None)


def test_backtests_never_touch_live_rule_counters():
    from backend.app.ai_brain.gate_chain import GateCapabilities

    assert GateCapabilities.for_backtest({}).increment_rule_triggers is False
    assert GateCapabilities.for_live_scan().increment_rule_triggers is True
    assert GateCapabilities.for_live_scan().check_reentry_guard and GateCapabilities.for_plan_dispatch().check_reentry_guard


# --- the whole scan path, with only Gemini and the clock mocked ---------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision,confidence,bias,armed",
    [
        ("PRE_TRIGGER", 0.70, "BULLISH_WATCH", True),
        ("WAIT", 0.60, "BULLISH_WATCH", True),
        ("WAIT", 0.25, "BULLISH_WATCH", False),  # low-conviction WAIT must not become a trade
        ("WAIT", 0.80, "BEARISH_WATCH", False),  # nor one against the trend
    ],
)
async def test_scan_arms_scalp_and_swing_plans(test_engine, decision, confidence, bias, armed):
    import json
    from decimal import Decimal
    from unittest.mock import patch

    from sqlalchemy.orm import sessionmaker

    from backend.app.ai_brain.gemini_supervisor import gemini_supervisor
    from backend.app.db.models import AppSettings, GeminiAnalysisReport, TradeLedger, TradePlan, TradingPairBot

    h1 = _bars(_wave(140, 1.5))
    price = float(h1["close"].iloc[-1])
    dfs = {
        "M1": _bars(_wave(140, 0.02, amp=0.5, base=price - 2.8), freq="1min"),
        "M5": _bars(_wave(140, 0.1, amp=1.0, base=price - 14), freq="5min"),
        "M15": _bars(_wave(140, 0.4, amp=2.0, base=price - 56), freq="15min"),
        "H1": h1,
        "H2": _bars(_wave(140, 3.0, base=price - 420), freq="2h"),
        "H4": _bars(_wave(140, 5.0, base=price - 700), freq="4h"),
        "D1": _bars(_wave(40, 5.0, amp=20.0, base=price - 200), freq="1D", rng=60.0),
    }
    seen = []

    async def fake_analyze(packet, account_type="DEMO", db=None, **_):
        seen.append(packet.scan_mode)
        zone = {"trigger_zone_low": price - 3, "trigger_zone_high": price - 1, "invalidation_price": price - 9,
                "watch_bias": bias, "trade_style": "SWING"}
        return GeminiAnalysisReport(
            account_type=account_type, symbol=packet.symbol, scanned_at_utc=datetime.now(timezone.utc),
            market_regime="TRENDING_EXPANSION", decision=decision, recommended_mode="NONE",
            confidence=Decimal(str(confidence)), execution_status="WAITING", readiness_pct=0,
            upcoming_setup_json=json.dumps(zone), raw_snapshot_json=json.dumps({"output": {}}),
        )

    with sessionmaker(bind=test_engine)() as db:
        st = db.query(AppSettings).filter_by(id=1).one()
        pair = db.query(TradingPairBot).filter_by(symbol="GOLD#").one()
        old = (st.execution_mode, pair.enabled, pair.scalp_enabled, pair.swing_enabled)
        st.execution_mode, pair.enabled = "AUTO", True
        db.query(TradeLedger).filter(TradeLedger.symbol.in_(["GOLD", "GOLD#"])).delete(synchronize_session=False)
        try:
            for mode in ("SCALP", "SWING"):
                pair.scalp_enabled, pair.swing_enabled = mode == "SCALP", mode == "SWING"
                db.query(TradePlan).filter_by(symbol="GOLD#").delete()
                db.commit()
                with patch.object(gemini_supervisor, "analyze_pair", side_effect=fake_analyze), \
                     patch("backend.app.ai_brain.scheduler.is_symbol_trading_open", return_value=True):
                    await scheduler.execute_pair_scan("GOLD#", db=db, bypass_circuit_breaker=True, custom_timeframe_dfs=dfs)
                plans = db.query(TradePlan).filter_by(symbol="GOLD#", status="ARMED").all()
                assert seen[-1] == mode
                assert [(p.mode, p.direction) for p in plans] == ([(mode, "BUY")] if armed else [])
        finally:
            db.query(TradePlan).filter_by(symbol="GOLD#").delete()
            st.execution_mode, pair.enabled, pair.scalp_enabled, pair.swing_enabled = old
            db.commit()
