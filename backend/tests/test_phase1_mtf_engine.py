"""Phase 1 Multi-Timeframe Engine Verification Gate Tests (1.1 through 1.5)."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch
import numpy as np
import pandas as pd
import pytest

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import AppSettings, TradePlan
from backend.app.ai_brain.swing_structure_engine import (
    UNIFIED_MTF_PROFILE,
    check_htf_counter_trend_gate,
    compute_htf_bias_consensus,
    compute_short_horizon_targets,
)
from backend.app.ai_brain.m1_trigger_watcher import (
    M1TriggerWatcher,
    evaluate_m1_trigger,
)
from backend.app.ai_brain.position_manager import compute_hwm_target_sl
from backend.app.ai_brain.market_packet import TIMEFRAME_MAP as MP_TF_MAP
from backend.app.strategy_lab.backtester import TIMEFRAME_MAP as BT_TF_MAP


def _make_trending_bars(
    start_price: float,
    step: float,
    count: int = 80,
    freq: str = "h",
    amp: float = 1.5,
) -> pd.DataFrame:
    """Deterministic shaped trend fixture (not a random walk)."""
    times = pd.date_range(end=now_utc(), periods=count, freq=freq)
    rows = []
    for i in range(count):
        wave = np.sin(i / 3.0) * amp
        o = start_price + i * step + wave
        c = o + step * 0.9
        h = max(o, c) + max(0.8, abs(step) * 0.6)
        l = min(o, c) - max(0.8, abs(step) * 0.6)
        rows.append(
            {
                "time": times[i],
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "tick_volume": 150,
                "spread": 15,
            }
        )
    return pd.DataFrame(rows)


def _make_flat_bars(price: float = 2650.0, count: int = 80, freq: str = "h") -> pd.DataFrame:
    times = pd.date_range(end=now_utc(), periods=count, freq=freq)
    rows = []
    for i in range(count):
        delta = 1.5 if (i % 2 == 0) else -1.5
        rows.append(
            {
                "time": times[i],
                "open": price,
                "high": price + 2.0,
                "low": price - 2.0,
                "close": price + delta,
                "tick_volume": 100,
                "spread": 15,
            }
        )
    return pd.DataFrame(rows)


def _make_m15_swing_fixture() -> pd.DataFrame:
    """Deterministic M15 structure with explicit confirmed left=3/right=3 swing highs and lows."""
    count = 56
    times = pd.date_range(end=now_utc(), periods=count, freq="15min")
    anchors = {
        0: 2648.0,
        12: 2642.0,
        24: 2662.0,
        31: 2652.0,
        38: 2674.0,
        48: 2646.0,
        55: 2650.0,
    }
    xs = sorted(anchors.keys())
    ys = [anchors[k] for k in xs]
    mids = np.interp(np.arange(count), xs, ys)

    rows = []
    for i in range(count):
        m = float(mids[i])
        h = m + 1.2
        l = m - 1.2
        if i == 24:
            h = 2663.0
        if i == 38:
            h = 2675.0
        if i == 48:
            l = 2644.5
        rows.append(
            {
                "time": times[i],
                "open": round(m - 0.3, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(m + 0.2, 2),
                "tick_volume": 180,
                "spread": 15,
            }
        )
    return pd.DataFrame(rows)


def test_11_h2_support_and_htf_consensus():
    assert MP_TF_MAP["H2"] == 16386
    assert BT_TF_MAP["H2"] == 16386
    assert UNIFIED_MTF_PROFILE["htf_bias_tfs"] == ["H4", "H2", "H1"]
    assert UNIFIED_MTF_PROFILE["structure_tf"] == "M15"
    assert UNIFIED_MTF_PROFILE["entry_tf"] == "M1"

    bull_h4 = _make_trending_bars(2550.0, +1.5, count=80, freq="4h")
    bull_h2 = _make_trending_bars(2600.0, +1.0, count=80, freq="2h")
    bull_h1 = _make_trending_bars(2620.0, +0.8, count=80, freq="h")
    bear_h1 = _make_trending_bars(2720.0, -0.8, count=80, freq="h")
    flat_h2 = _make_flat_bars(2650.0, count=80, freq="2h")

    res_all = compute_htf_bias_consensus(bull_h4, bull_h2, bull_h1, symbol="GOLD#")
    assert res_all["consensus"] == "BULLISH"
    assert res_all["htf_bias"] == "ONLY_BUY"

    res_h2_neut = compute_htf_bias_consensus(bull_h4, flat_h2, bull_h1, symbol="GOLD#")
    assert res_h2_neut["consensus"] == "BULLISH"
    assert res_h2_neut["per_tf"]["H2"] == "NEUTRAL"

    res_disagree = compute_htf_bias_consensus(bull_h4, bull_h2, bear_h1, symbol="GOLD#")
    assert res_disagree["consensus"] == "NEUTRAL"
    assert res_disagree["htf_bias"] == "NEUTRAL_WAIT"

    ok_trend, _ = check_htf_counter_trend_gate("GOLD#", "BUY", res_disagree["htf_bias"])
    assert ok_trend is False
    ok_fade, _ = check_htf_counter_trend_gate(
        "GOLD#", "BUY", res_disagree["htf_bias"], setup_archetype="RANGE_EXTREME_FADE"
    )
    assert ok_fade is True


def test_12_m15_swing_targets_provenance_and_caps():
    df_m15 = _make_m15_swing_fixture()
    d1_times = pd.date_range(end=now_utc(), periods=20, freq="D")
    df_d1 = pd.DataFrame(
        {
            "time": d1_times,
            "open": [2640.0] * 20,
            "high": [2670.0] * 20,
            "low": [2630.0] * 20,
            "close": [2650.0] * 20,
            "tick_volume": [1000] * 20,
            "spread": [15] * 20,
        }
    )

    entry = 2650.0
    res = compute_short_horizon_targets(
        symbol="GOLD#",
        direction="BUY",
        entry=entry,
        mode="SCALP",
        df_m15=df_m15,
        df_d1=df_d1,
        exclude_forming=False,
        spread_price=0.20,
        max_atr_mult_n=6.0,
    )

    assert res["structure_tf"] == "M15"
    assert res["valid_target"] is True
    assert res["candidate_sl"] < entry < res["candidate_tp1"] <= res["candidate_tp2"]
    assert "M15" in res["tp1_source"]
    assert len(res["candidate_levels"]) >= 2
    assert 2660.0 <= res["candidate_tp1"] < 2663.0

    assert abs(res["candidate_tp2"] - entry) <= (0.5 * res["adr_14"]) + 0.05
    assert abs(res["candidate_tp2"] - entry) <= (6.0 * res["m15_atr_14"]) + 0.05

    res_tight = compute_short_horizon_targets(
        symbol="GOLD#",
        direction="BUY",
        entry=entry,
        mode="SCALP",
        df_m15=df_m15,
        df_d1=df_d1,
        exclude_forming=False,
        spread_price=0.20,
        max_atr_mult_n=1.0,
    )
    assert res_tight["was_adr_clamped"] is True
    assert len(res_tight["caps_applied"]) >= 1
    assert res_tight["valid_target"] is False


@pytest.mark.asyncio
async def test_13_m1_trigger_watcher_lifecycle_and_zero_gemini_calls(db_session):
    st = db_session.query(AppSettings).filter_by(id=1).first()
    st.execution_mode = "COPILOT"
    db_session.commit()

    now = now_utc()
    db_session.query(TradePlan).filter_by(symbol="GOLD#").delete()
    db_session.commit()

    plan = TradePlan(
        account_type="DEMO",
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2648.00"),
        zone_high=Decimal("2652.00"),
        invalidation_price=Decimal("2644.00"),
        required_trigger_type="M1_CHOCH",
        htf_bias_consensus="BULLISH",
        setup_archetype="LIQUIDITY_SWEEP_REVERSAL",
        confidence=Decimal("0.85"),
        ttl_minutes=60,
        armed_at_utc=now,
        expires_at_utc=now + timedelta(minutes=60),
        thesis_text="Phase 1.3 M1 CHOCH test plan",
    )
    db_session.add(plan)
    db_session.commit()

    m1_times = pd.date_range(end=now, periods=20, freq="min")
    m1_rows = []
    for i in range(20):
        if i < 18:
            o, h, l, c = 2649.5, 2650.2, 2649.0, 2649.8
        elif i == 18:
            o, h, l, c = 2649.6, 2651.8, 2649.4, 2651.5
        else:
            o, h, l, c = 2651.5, 2651.7, 2651.2, 2651.4
        m1_rows.append(
            {"time": m1_times[i], "open": o, "high": h, "low": l, "close": c, "tick_volume": 120, "spread": 12}
        )
    df_m1 = pd.DataFrame(m1_rows)
    df_m15 = _make_m15_swing_fixture()
    bull_h4 = _make_trending_bars(2550.0, +1.5, count=80, freq="4h")
    bull_h2 = _make_trending_bars(2600.0, +1.0, count=80, freq="2h")
    bull_h1 = _make_trending_bars(2620.0, +0.8, count=80, freq="h")

    watcher = M1TriggerWatcher(session_factory=lambda: db_session)

    gemini_mock = AsyncMock(side_effect=AssertionError("Gemini MUST NEVER be called in Stage B!"))
    with patch("backend.app.ai_brain.gemini_supervisor.gemini_supervisor.analyze_pair", new=gemini_mock):
        outcomes = await watcher.check_armed_plans(
            db=db_session,
            custom_dfs_by_symbol={
                "GOLD#": {"M1": df_m1, "M15": df_m15, "H1": bull_h1, "H2": bull_h2, "H4": bull_h4}
            },
            now_dt=now,
        )

    gemini_mock.assert_not_called()
    assert len(outcomes) == 1
    assert outcomes[0]["status"] == "TRIGGERED"
    db_session.refresh(plan)
    assert plan.status in ("TRIGGERED", "DISPATCH_BLOCKED")

    plan_inv = TradePlan(
        account_type="DEMO",
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2648.00"),
        zone_high=Decimal("2652.00"),
        invalidation_price=Decimal("2644.00"),
        required_trigger_type="M1_CHOCH",
        htf_bias_consensus="BULLISH",
        ttl_minutes=60,
        armed_at_utc=now,
        expires_at_utc=now + timedelta(minutes=60),
    )
    df_m1_bad = df_m1.copy()
    df_m1_bad.loc[18, "close"] = 2642.5
    df_m1_bad.loc[18, "low"] = 2642.0
    ev_inv = evaluate_m1_trigger(plan_inv, df_m1_bad, 12, 35, now_dt=now)
    assert ev_inv["action"] == "INVALIDATED"

    ev_exp = evaluate_m1_trigger(plan_inv, df_m1, 12, 35, now_dt=now + timedelta(minutes=65))
    assert ev_exp["action"] == "EXPIRED"


def test_15_position_manager_scales_hwm_ladder_for_tight_tp1():
    be_sl, tier, label = compute_hwm_target_sl(
        direction="BUY",
        entry_p=2650.0,
        initial_sl=2640.0,
        cur_sl=2640.0,
        peak_r=0.42,
        spread_price=0.20,
        digits=2,
        tp1_p=2658.0,
    )
    assert tier == "TIER_1_BE"
    assert be_sl is not None and be_sl > 2650.0
    assert "50%" in label
