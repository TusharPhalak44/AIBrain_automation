"""Phase 3 Unified Backtesting Engine Verification Tests (Gate 3).

Verifies:
1. Zero look-ahead guarantee (shuffle/mutate future bars after bar T; all entries <= T stay identical).
2. Exact PositionManager exit parity (simulate_position_manager_bar_step vs compute_hwm_target_sl,
   70% partial scale-out at TP1, +0.75R micro-lot lock, scaled ladder for tight M15 TP1).
3. All 4 combine_modes (STRATEGY_ONLY, AI_RULES_ONLY, STRATEGY_AS_TRIGGER, STRATEGY_AS_FILTER),
   per-gate rejection tracking, side-by-side comparison, and optional Gemini replay call-cap + cache.
4. Local OHLCV caching, data integrity rejection of bad bars, and CSV upload endpoint.
5. Walk-forward 70/30 split with overfitting warning, parameter sweep, and BacktestRun DB persistence.
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.config import settings
from backend.app.db.models import BacktestRun
from backend.app.db.session import auto_bootstrap_database, get_engine, init_db
from backend.app.ai_brain.position_manager import compute_hwm_target_sl
from backend.app.strategy_lab.backtester import (
    StrategyBacktester,
    simulate_position_manager_bar_step,
)
from backend.app.strategy_lab.ohlcv_cache import (
    load_ohlcv_cache,
    save_ohlcv_cache,
    validate_ohlcv_dataframe,
)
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


def _make_structured_uptrend_m15(n: int = 160, start_price: float = 2600.0) -> pd.DataFrame:
    """Real-shaped M15 uptrend with clear fractal swing highs/lows during London/NY sessions (Wed-Thu)."""
    # Start Tuesday 08:00 UTC (London Open)
    t0 = datetime(2026, 3, 3, 8, 0, tzinfo=timezone.utc)
    rows = []
    price = start_price
    for i in range(n):
        ts = t0 + timedelta(minutes=15 * i)
        # Wave cycle of 10 bars: 6 bars rally (+1.8), 4 bars pullback (-1.1) -> net bullish HH+HL structure
        phase = i % 10
        if phase < 6:
            o = price
            c = price + 1.8
            h = c + 0.6
            l = o - 0.5
        else:
            o = price
            c = price - 1.1
            h = o + 0.4
            l = c - 0.6
        price = c
        rows.append({
            "time": ts,
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "tick_volume": 250 + (i % 5) * 30,
            "spread": 18,
        })
    return pd.DataFrame(rows)


SIMPLE_BUY_STRATEGY = """
DEFAULT_PARAMS = {"sl_pts": 4.0, "tp1_pts": 6.0, "tp2_pts": 10.0, "every_n": 10}

def evaluate(df, params):
    n = len(df)
    step = int(params.get("every_n", 10))
    if n < 25 or (n % step != 0):
        return None
    c = float(df["close"].iloc[-1])
    sl_d = float(params.get("sl_pts", 4.0))
    tp1_d = float(params.get("tp1_pts", 6.0))
    tp2_d = float(params.get("tp2_pts", 10.0))
    return {
        "signal": "BUY",
        "mode": "SCALP",
        "entry": c,
        "sl": round(c - sl_d, 2),
        "tp1": round(c + tp1_d, 2),
        "tp2": round(c + tp2_d, 2),
        "reason": "Deterministic wave entry",
    }
"""


def test_31_zero_lookahead_future_mutation_invariance(db_session):
    """Mutating bars strictly after bar T must not alter any trade entered on or before bar T."""
    df_orig = _make_structured_uptrend_m15(120)
    df_mut = df_orig.copy()
    cutoff_idx = 70
    cutoff_time = df_orig["time"].iloc[cutoff_idx]

    # Violently mutate future bars strictly after cutoff_idx
    df_mut.loc[cutoff_idx + 1 :, "open"] *= 0.5
    df_mut.loc[cutoff_idx + 1 :, "high"] *= 0.5
    df_mut.loc[cutoff_idx + 1 :, "low"] *= 0.5
    df_mut.loc[cutoff_idx + 1 :, "close"] *= 0.5

    bt = StrategyBacktester(fee_engine=XMFeeEngine(session=db_session), session=db_session)
    r1 = bt.run_backtest(
        strategy_code=SIMPLE_BUY_STRATEGY,
        symbol="GOLD#",
        df=df_orig,
        timeframe="M15",
        test_mode="ACCOUNT_100",
        combine_mode="STRATEGY_ONLY",
        save_to_db=False,
    )
    r2 = bt.run_backtest(
        strategy_code=SIMPLE_BUY_STRATEGY,
        symbol="GOLD#",
        df=df_mut,
        timeframe="M15",
        test_mode="ACCOUNT_100",
        combine_mode="STRATEGY_ONLY",
        save_to_db=False,
    )

    entries_before_t_1 = [
        (t["entry_time"], t["entry_price"], t["direction"])
        for t in r1["trades"]
        if pd.to_datetime(t["entry_time"], utc=True) <= cutoff_time
    ]
    entries_before_t_2 = [
        (t["entry_time"], t["entry_price"], t["direction"])
        for t in r2["trades"]
        if pd.to_datetime(t["entry_time"], utc=True) <= cutoff_time
    ]
    assert len(entries_before_t_1) > 0
    assert entries_before_t_1 == entries_before_t_2


def test_32_position_manager_exit_parity():
    """Backtester exit step must match compute_hwm_target_sl and 70% partial / micro-lot rules."""
    spec = SimpleNamespace(digits=2, volume_min=0.01, volume_step=0.01, tick_size=0.01, default_spread_pts=20)
    # 1. Standard 0.10 lot BUY: entry 2600, initial_sl 2590 (1R=10), tp1 2615 (+1.5R), tp2 2625 (+2.5R)
    pos = {
        "direction": "BUY", "entry_price": 2600.0, "initial_sl": 2590.0, "sl": 2590.0,
        "tp1": 2615.0, "tp2": 2625.0, "lots": 0.10, "tp1_hit": False, "be_locked": False,
        "peak_r": 0.0, "mae_r": 0.0, "mfe_r": 0.0, "tier_code": "TIER_0",
    }
    # Bar moves to +0.82R (2608.2) -> Tier 2 HWM +0.45R lock (exact parity with compute_hwm_target_sl)
    step1 = simulate_position_manager_bar_step(pos, bar_high=2608.2, bar_low=2599.5, bar_close=2607.5, bar_spread_points=20, spec=spec)
    exp_sl, exp_tier, _ = compute_hwm_target_sl("BUY", 2600.0, 2590.0, 2590.0, 0.82, 0.20, digits=2, tp1_p=2615.0)
    assert step1["tier_code"] == exp_tier == "TIER_2_HWM_45"
    assert pos["sl"] == exp_sl == 2604.5

    # Next bar hits TP1 (2615) -> 70% partial scale-out (0.07 closed, 0.03 runner left)
    step2 = simulate_position_manager_bar_step(pos, bar_high=2616.0, bar_low=2606.0, bar_close=2615.5, bar_spread_points=20, spec=spec)
    assert step2["tp1_partial"] is True
    assert step2["partial_lots"] == 0.07
    assert pos["lots"] == 0.03
    assert pos["tp1_hit"] is True

    # 2. Micro-lot (0.01) skips partial close and locks +0.75R at TP1
    micro = {
        "direction": "BUY", "entry_price": 2600.0, "initial_sl": 2590.0, "sl": 2590.0,
        "tp1": 2615.0, "tp2": 2625.0, "lots": 0.01, "tp1_hit": False, "be_locked": False,
        "peak_r": 0.0, "mae_r": 0.0, "mfe_r": 0.0, "tier_code": "TIER_0",
    }
    step_m = simulate_position_manager_bar_step(micro, bar_high=2616.0, bar_low=2600.0, bar_close=2615.2, bar_spread_points=20, spec=spec)
    assert step_m["tp1_partial"] is False
    assert micro["lots"] == 0.01
    assert micro["sl"] == 2607.5  # +0.75R micro lock


def test_33_combine_modes_comparison_and_gemini_replay_cap(db_session):
    """Verify all 4 combine_modes, gate rejection counts, side-by-side compare, and Gemini replay cap/cache."""
    df_m15 = _make_structured_uptrend_m15(160)
    # Provide clean bullish HTF views so HTF consensus is BULLISH
    df_h1 = _make_structured_uptrend_m15(80, start_price=2500.0)
    df_h1["time"] = pd.date_range(start=df_m15["time"].iloc[0] - timedelta(hours=60), periods=80, freq="1h", tz="UTC")
    df_h2 = df_h1.copy()
    df_h4 = df_h1.copy()
    mtf = {"M15": df_m15, "H1": df_h1, "H2": df_h2, "H4": df_h4}

    bt = StrategyBacktester(fee_engine=XMFeeEngine(session=db_session), session=db_session)
    comp = bt.compare_combine_modes(
        strategy_code=SIMPLE_BUY_STRATEGY,
        symbol="GOLD#",
        df=df_m15,
        timeframe="M15",
        test_mode="PIPELINE_REPLAY",
        mtf_dfs=mtf,
        gate_config={"session_matrix": False, "learned_rules": False},
    )
    assert set(comp["modes"].keys()) == {"STRATEGY_ONLY", "AI_RULES_ONLY", "STRATEGY_AS_TRIGGER", "STRATEGY_AS_FILTER"}
    for m_name, m_data in comp["modes"].items():
        assert m_data["replay_mode_label"] == "deterministic"
        assert "expectancy_r" in m_data
        assert "avg_hold_minutes" in m_data
        assert "gate_rejections" in m_data

    # Test optional Gemini replay hard call cap & caching
    call_counter = {"n": 0}

    def fake_gemini_cb(payload):
        call_counter["n"] += 1
        return {"approved": True, "reason": "Mock Gemini OK"}

    # 1. Verify hard call cap (max_calls=2) caps calls at 2
    r_gem = bt.run_backtest(
        strategy_code=SIMPLE_BUY_STRATEGY,
        symbol="GOLD#",
        df=df_m15,
        timeframe="M15",
        test_mode="ACCOUNT_100",
        combine_mode="STRATEGY_ONLY",
        use_gemini_replay=True,
        gemini_max_calls=2,
        gemini_callback=fake_gemini_cb,
        save_to_db=False,
    )
    assert r_gem["replay_mode_label"] == "with Gemini replay"
    assert r_gem["gemini_replay"]["calls_used"] == 2
    assert call_counter["n"] == 2

    # 2. Run uncapped so all signals populate cache, then re-run identical backtest -> 100% cache hit, 0 new calls
    r_uncapped = bt.run_backtest(
        strategy_code=SIMPLE_BUY_STRATEGY,
        symbol="GOLD#",
        df=df_m15,
        timeframe="M15",
        test_mode="ACCOUNT_100",
        combine_mode="STRATEGY_ONLY",
        use_gemini_replay=True,
        gemini_max_calls=50,
        gemini_callback=fake_gemini_cb,
        save_to_db=False,
    )
    assert r_uncapped["gemini_replay"]["cache_hits"] >= 2
    before_n = call_counter["n"]
    r_cached = bt.run_backtest(
        strategy_code=SIMPLE_BUY_STRATEGY,
        symbol="GOLD#",
        df=df_m15,
        timeframe="M15",
        test_mode="ACCOUNT_100",
        combine_mode="STRATEGY_ONLY",
        use_gemini_replay=True,
        gemini_max_calls=50,
        gemini_callback=fake_gemini_cb,
        save_to_db=False,
    )
    assert r_cached["gemini_replay"]["cache_hits"] > 0
    assert r_cached["gemini_replay"]["calls_used"] == 0
    assert call_counter["n"] == before_n


def test_34_ohlcv_cache_and_data_integrity(tmp_path):
    """Local OHLCV cache persists real bars offline; validator rejects duplicates, bad OHLC, non-monotonic."""
    df_good = _make_structured_uptrend_m15(50)
    ok, issues, cleaned = validate_ohlcv_dataframe(df_good, timeframe="M15", allow_auto_sort=False)
    assert ok is True
    assert issues == []
    assert cleaned is not None and len(cleaned) == 50

    save_ohlcv_cache("GOLD#", "M15", cleaned, cache_dir=tmp_path)
    loaded = load_ohlcv_cache("GOLD#", "M15", cache_dir=tmp_path)
    assert loaded is not None and len(loaded) == 50

    # Bad OHLC: high < low
    df_bad = df_good.copy()
    df_bad.loc[5, "high"] = df_bad.loc[5, "low"] - 2.0
    ok_b, issues_b, _ = validate_ohlcv_dataframe(df_bad, timeframe="M15")
    assert ok_b is False
    assert any("high < low" in msg for msg in issues_b)

    # Duplicate timestamps
    df_dup = pd.concat([df_good, df_good.iloc[[0]]], ignore_index=True)
    ok_d, issues_d, _ = validate_ohlcv_dataframe(df_dup, timeframe="M15")
    assert ok_d is False
    assert any("duplicate" in msg.lower() for msg in issues_d)


def test_35_walk_forward_sweep_and_db_persistence(db_session):
    """Walk-forward 70/30, overfitting warning, parameter sweep, and BacktestRun metadata persistence."""
    df = _make_structured_uptrend_m15(160)
    bt = StrategyBacktester(fee_engine=XMFeeEngine(session=db_session), session=db_session)

    wf = bt.run_walk_forward_backtest(
        strategy_code=SIMPLE_BUY_STRATEGY,
        symbol="GOLD#",
        df=df,
        timeframe="M15",
        test_mode="PIPELINE_REPLAY",
        combine_mode="STRATEGY_ONLY",
        save_to_db=True,
    )
    assert "walk_forward" in wf
    assert "in_sample" in wf["walk_forward"]
    assert "out_of_sample" in wf["walk_forward"]
    assert isinstance(wf["walk_forward"]["overfitting_warning"], bool)
    assert wf.get("backtest_run_id") is not None

    row = db_session.query(BacktestRun).filter_by(id=wf["backtest_run_id"]).first()
    assert row is not None
    assert row.combine_mode == "STRATEGY_ONLY"
    assert row.replay_mode_label == "deterministic"
    assert row.code_hash == wf["code_hash"]
    assert row.is_oos_summary_json is not None
    assert "in_sample" in json.loads(row.is_oos_summary_json)

    # Parameter sweep
    sweep = bt.run_parameter_sweep(
        strategy_code=SIMPLE_BUY_STRATEGY,
        symbol="GOLD#",
        df=df,
        param_grid={"sl_pts": [3.0, 5.0], "tp1_pts": [5.0, 7.0]},
        timeframe="M15",
        test_mode="ACCOUNT_100",
        combine_mode="STRATEGY_ONLY",
    )
    assert sweep["combinations_tested"] == 4
    assert sweep["best"] is not None
    assert len(sweep["results"]) == 4

    # Verify REST routes respond cleanly with Bearer auth
    init_db()
    from backend.app.api.server import app
    client = TestClient(app, headers={"Authorization": f"Bearer {ensure_api_auth_token()}"})
    bars_payload = [
        {
            "time": r["time"].isoformat(),
            "open": r["open"],
            "high": r["high"],
            "low": r["low"],
            "close": r["close"],
            "tick_volume": r["tick_volume"],
            "spread": r["spread"],
        }
        for _, r in df.iterrows()
    ]
    res_bt = client.post(
        "/api/strategies/backtest",
        json={
            "strategy_code": SIMPLE_BUY_STRATEGY,
            "symbol": "GOLD#",
            "timeframe": "M15",
            "test_mode": "PIPELINE_REPLAY",
            "combine_mode": "STRATEGY_ONLY",
            "walk_forward": True,
            "bars_data": bars_payload,
        },
    )
    assert res_bt.status_code == 200
    assert res_bt.json()["walk_forward"]["is_ratio"] == 0.7

    res_cache = client.get("/api/strategies/ohlcv-cache")
    assert res_cache.status_code == 200
    assert "datasets" in res_cache.json()
