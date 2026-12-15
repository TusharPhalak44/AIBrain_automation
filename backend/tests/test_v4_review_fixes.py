"""Regression tests for the V4 code-review fixes.

Pure tests (no MT5/MySQL): MT5 bar-time correction, miner conjunction pool, winners-preserved calc.
DB tests (need the test MySQL like the other learning tests): forward-only edge evidence, paused-cell recovery,
conservative unproven-cell risk, minable-block filter.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import numpy as np
import pandas as pd

from backend.app.core.clock_sync import get_bar_time_offset_sec, mt5_epochs_to_utc
from backend.app.core.config import settings


# ---------------------------------------------------------------------------
# MT5 bar timestamps are broker SERVER time, not UTC
# ---------------------------------------------------------------------------
def test_mt5_epochs_to_utc_removes_server_offset():
    label = int(pd.Timestamp("2026-01-05 12:00", tz="UTC").timestamp())  # server wall clock 12:00 (GMT+2)
    out = mt5_epochs_to_utc(pd.Series([label]), offset_sec=7200)
    assert out.iloc[0] == pd.Timestamp("2026-01-05 10:00", tz="UTC")

    summer = mt5_epochs_to_utc(pd.Series([label]), offset_sec=10800)  # GMT+3
    assert summer.iloc[0] == pd.Timestamp("2026-01-05 09:00", tz="UTC")


def test_bar_time_offset_never_bogus_without_fresh_tick():
    off = get_bar_time_offset_sec()
    assert isinstance(off, int)
    # Always the configured value or at most one DST hour away from it (never a stale-weekend-tick artefact)
    assert abs(off - int(settings.BROKER_TZ_OFFSET_SEC)) <= 3600


# ---------------------------------------------------------------------------
# Pattern miner: categorical flags must be able to enter the conjunction pool
# ---------------------------------------------------------------------------
def _planted_frame(n=300, seed=7):
    rng = np.random.default_rng(seed)
    sessions = rng.choice(["ASIAN", "LONDON", "NEW_YORK", "OFF_HOURS"], size=n)
    conflict = rng.random(n) < 0.4
    r = rng.normal(0.2, 0.5, size=n)
    bad = (sessions == "ASIAN") & conflict
    r[bad] = rng.normal(-1.5, 0.3, size=int(bad.sum()))
    df = pd.DataFrame(
        {
            "spread_pct_of_sl": rng.uniform(0, 30, n),
            "sl_atr_mult": rng.uniform(0.5, 4.0, n),
            "adr_used_pct": rng.uniform(20, 100, n),
            "dealing_range_pct": rng.uniform(0, 100, n),
            "planned_rr": rng.uniform(1.2, 3.0, n),
            "session": sessions,
            "htf_bias_conflict": conflict,
        }
    )
    return df, r


def test_conjunction_pool_includes_categorical_flags_when_ranked():
    from backend.app.ai_brain.learning.pattern_miner import generate_candidate_hypotheses

    df, r = _planted_frame()
    ranked = generate_candidate_hypotheses(df, rank_outcome=r)
    conj_ids = [hid for hid, _ in ranked if "__AND__" in hid]
    assert any("session==" in h and "htf_bias_conflict" in h for h in conj_ids), conj_ids[:10]


def test_miner_finds_planted_conjunction_and_ignores_noise():
    from backend.app.ai_brain.learning.pattern_miner import mine_patterns

    df, r = _planted_frame(n=600)
    df["effective_r"] = r
    df["entry_time_utc"] = pd.date_range("2026-01-01", periods=len(df), freq="h", tz="UTC")
    res = mine_patterns(df, min_history=100, min_support=30, seed=11)
    ids = [h["hypothesis_id"] for h in res["eligible_hypotheses"]]
    assert any("session==ASIAN" in h or "htf_bias_conflict" in h for h in ids), ids

    noise = df.copy()
    noise["effective_r"] = np.random.default_rng(3).normal(0.1, 0.8, size=len(noise))
    res_noise = mine_patterns(noise, min_history=100, min_support=30, seed=11)
    assert res_noise["eligible_hypotheses"] == []


# ---------------------------------------------------------------------------
# Nightly job helpers
# ---------------------------------------------------------------------------
def test_winners_preserved_is_computed_not_hardcoded():
    from backend.app.ai_brain.learning.nightly_job import _winners_preserved_pct

    df = pd.DataFrame(
        {
            "session": ["ASIAN"] * 4 + ["LONDON"] * 6,
            # ASIAN: 1 winner, 3 losers. LONDON: 3 winners, 3 losers
            "effective_r": [1.0, -1.0, -1.0, -1.0, 1.0, 1.0, 1.0, -1.0, -1.0, -1.0],
        }
    )
    cond = {"field": "session", "op": "==", "value": "ASIAN"}
    # 4 winners in total, 1 of them inside the blocked subgroup -> 75% preserved
    assert _winners_preserved_pct(df, cond) == Decimal("75.00")


# ---------------------------------------------------------------------------
# DB-backed: evidence rules for the edge gate and adaptive risk
# ---------------------------------------------------------------------------
def _seed(db, *, symbol, status, source, r=None, would=None, gate=None, session="LONDON_OPEN", i=0, base=None):
    from backend.app.ai_brain.learning.feature_store import record_trade_feature

    base = base or datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc)
    tf = record_trade_feature(
        db,
        symbol=symbol,
        mode="SCALP",
        direction="BUY",
        source=source,
        status=status,
        entry_price=100.0 + i * 0.01,
        sl=99.0,
        tp1=101.5,
        tp2=102.5,
        entry_time_utc=base + timedelta(minutes=10 * i),
        blocked_by_gate=gate,
        realized_r=r,
        features={"session": session},
        dedup_key=f"rv_{symbol}_{status}_{source}_{i}",
        commit=False,
    )
    if would is not None:
        tf.would_have_r = Decimal(str(would))
    return tf


def test_backtest_trades_never_count_as_proven_edge(db_session):
    from backend.app.ai_brain.learning.scorecard_engine import compute_global_edge_summary
    from backend.app.db.models import TradeFeature

    db_session.query(TradeFeature).delete(synchronize_session=False)
    for i in range(60):
        _seed(db_session, symbol="GOLD#", status="TAKEN", source="BACKTEST", r=1.0, i=i)
    db_session.commit()
    summary = compute_global_edge_summary(db_session)
    assert summary["trades"] == 0
    assert summary["has_proven_edge"] is False


def test_paused_cell_can_recover_from_shadow_outcomes(db_session):
    from backend.app.ai_brain.learning.scorecard_engine import get_cell_risk_multiplier
    from backend.app.db.models import TradeFeature

    db_session.query(TradeFeature).delete(synchronize_session=False)
    for i in range(20):
        _seed(db_session, symbol="GOLD#", status="TAKEN", source="PAPER", r=-1.0, i=i)
    db_session.commit()
    paused = get_cell_risk_multiplier(
        db_session, symbol="GOLD#", mode="SCALP", session="LONDON_OPEN", direction="BUY"
    )
    assert paused["paused"] is True

    # The paused cell keeps logging shadow setups; strong shadow results must be able to un-pause it.
    for i in range(40):
        _seed(
            db_session, symbol="GOLD#", status="BLOCKED", source="BLOCKED",
            would=2.0, gate="SCORECARD_PAUSED", i=100 + i,
        )
    db_session.commit()
    recovered = get_cell_risk_multiplier(
        db_session, symbol="GOLD#", mode="SCALP", session="LONDON_OPEN", direction="BUY"
    )
    assert recovered["paused"] is False


def test_unproven_cell_gets_conservative_risk_not_full(db_session):
    from backend.app.ai_brain.learning.scorecard_engine import get_cell_risk_multiplier

    res = get_cell_risk_multiplier(
        db_session, symbol="NZDUSD#", mode="SCALP", session="LONDON_OPEN", direction="BUY"
    )
    assert res["status"] == "INSUFFICIENT_SAMPLE"
    assert res["multiplier"] == 0.75


def test_only_minable_blocks_feed_the_miner(db_session):
    from backend.app.ai_brain.learning.nightly_job import _features_to_dataframe
    from backend.app.db.models import TradeFeature

    db_session.query(TradeFeature).delete(synchronize_session=False)
    _seed(db_session, symbol="GOLD#", status="BLOCKED", source="BLOCKED", would=1.0, gate="LEARNED_RULE", i=1)
    _seed(db_session, symbol="GOLD#", status="BLOCKED", source="BLOCKED", would=1.0, gate="SPREAD_FILTER", i=2)
    _seed(db_session, symbol="GOLD#", status="BLOCKED", source="BLOCKED", would=1.0, gate="1_POS_LOCK", i=3)
    db_session.commit()
    rows = db_session.query(TradeFeature).all()
    df = _features_to_dataframe(rows)
    assert len(df) == 1


def test_counterfactual_provider_rejects_truncated_window(monkeypatch):
    """Fix 2.4: Truncated M1 cache must fall through to a coarser TF that covers the full horizon."""
    from backend.app.ai_brain.learning import counterfactual_simulator as cs

    start = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc)

    # M1 only covers 20 minutes of the 3h horizon; M5 covers the full horizon
    m1_trunc = pd.DataFrame({"time": pd.date_range(start, periods=20, freq="min", tz="UTC"), "close": 100.0})
    m5_full = pd.DataFrame({"time": pd.date_range(start, end, freq="5min", tz="UTC"), "close": 100.0})

    def fake_load(sym, tf, date_from=None, date_to=None):
        if tf == "M1":
            return m1_trunc
        if tf == "M5":
            return m5_full
        return None

    monkeypatch.setattr(cs, "load_ohlcv_cache", fake_load)
    chosen = cs._default_bars_provider("GOLD#", start, end)
    assert chosen is not None
    assert len(chosen) == len(m5_full)


def test_copilot_rejects_stale_invalidated_setup_and_accepts_retcode_10008():
    """Fix 2.5 & 2.11: Stale Copilot setup whose SL was already breached is rejected (never re-anchored); retcode 10008 accepted."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import patch
    from backend.app.mt5_bridge.order_executor import order_executor

    class FakeMT5:
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        TRADE_ACTION_DEAL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        ORDER_FILLING_RETURN = 2

        def __init__(self, bid, ask, retcode=10008):
            self._bid = bid
            self._ask = ask
            self._retcode = retcode
            self.sent = 0

        def symbol_info(self, sym):
            return SimpleNamespace(digits=2, volume_min=0.01, volume_step=0.01, filling_mode=1)

        def symbol_select(self, sym, enable):
            return True

        def symbol_info_tick(self, sym):
            return SimpleNamespace(bid=self._bid, ask=self._ask, time=1700000000)

        def order_send(self, req):
            self.sent += 1
            return SimpleNamespace(retcode=self._retcode, order=55501, price=self._ask, comment="placed")

    # 1. BUY planned_sl=2640, live bid=2635 (already through stop!) -> MUST reject & send 0 orders
    mt5_stale = FakeMT5(bid=2635.0, ask=2635.2)
    with patch.dict("sys.modules", {"MetaTrader5": mt5_stale}), \
         patch("backend.app.mt5_bridge.order_executor.mt5_connector") as mock_conn:
        mock_conn.is_connected = True
        res_stale = asyncio.run(
            order_executor.execute_copilot_order(
                symbol="GOLD#",
                mode="SCALP",
                magic=1001,
                direction="BUY",
                lots=0.05,
                planned_entry=2650.0,
                planned_sl=2640.0,
                planned_tp2=2675.0,
                account_type="DEMO",
                paper_trading_enabled=False,
            )
        )
    assert res_stale.ok is False
    assert "invalidated" in res_stale.message.lower()
    assert mt5_stale.sent == 0

    # 2. Valid live quote + retcode 10008 (TRADE_RETCODE_PLACED) -> MUST succeed
    mt5_ok = FakeMT5(bid=2650.0, ask=2650.2, retcode=10008)
    with patch.dict("sys.modules", {"MetaTrader5": mt5_ok}), \
         patch("backend.app.mt5_bridge.order_executor.mt5_connector") as mock_conn:
        mock_conn.is_connected = True
        res_ok = asyncio.run(
            order_executor.execute_copilot_order(
                symbol="GOLD#",
                mode="SCALP",
                magic=1001,
                direction="BUY",
                lots=0.05,
                planned_entry=2650.0,
                planned_sl=2640.0,
                planned_tp2=2675.0,
                account_type="DEMO",
                paper_trading_enabled=False,
            )
        )
    assert res_ok.ok is True
    assert res_ok.ticket == 55501
    assert mt5_ok.sent == 1
