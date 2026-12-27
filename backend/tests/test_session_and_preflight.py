"""Unit tests for worker._session_matches, 1-month NO_SIGNALS preflight, and DSL min_bars."""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd

from backend.app.strategy_factory.research_memory import build_pair_research_summary, log_research_result
from backend.app.strategy_factory.search_space import CombinationSpec
from backend.app.strategy_factory.setup_dsl import DSLStrategyAdapter, SetupDSLSpec
from backend.app.strategy_factory.worker import _session_matches, preflight_1m_signal_check


def test_session_matches_all_canonical_windows_cover_expected_utc_hours():
    """ASIA, LONDON, NY, and LONDON_NY_OVERLAP must all match real infer_session_tag() hours."""
    for sw, expected_hour in [
        ("ASIA", 3),
        ("LONDON", 8),
        ("NY", 17),
        ("LONDON_NY_OVERLAP", 14),
        ("ALL", 22),
    ]:
        dt = datetime(2026, 12, 10, expected_hour, 30, tzinfo=timezone.utc)
        assert _session_matches(dt, sw) is True, f"{sw} failed to match UTC hour {expected_hour}"

    # Verify non-overlapping exclusions
    assert _session_matches(datetime(2026, 12, 10, 3, 30, tzinfo=timezone.utc), "LONDON_NY_OVERLAP") is False
    assert _session_matches(datetime(2026, 12, 10, 14, 30, tzinfo=timezone.utc), "ASIA") is False


def _make_45d_ohlcv() -> pd.DataFrame:
    times = pd.date_range("2026-10-01 00:00:00", periods=45 * 24, freq="1h", tz="UTC")
    base = 2600.0 + np.cumsum(np.sin(np.arange(len(times)) / 6.0) * 1.5)
    return pd.DataFrame(
        {
            "time": times,
            "open": base,
            "high": base + 3.0,
            "low": base - 3.0,
            "close": base + 0.5,
            "tick_volume": 100,
            "spread": 20,
        }
    )


class _AlwaysDeadStrategy:
    id = "dead_test_strat"
    params_schema = {}

    def signal(self, features, bars, params=None):
        return None


def test_preflight_1m_signal_check_rejects_zero_signal_candidate_with_reason():
    df = _make_45d_ohlcv()
    spec = CombinationSpec(
        strategy_id="dead_test_strat",
        strategy_params={},
        symbol="GOLD#",
        signal_tf="H1",
        trigger_tf="H1",
        htf_filter="NONE",
        session_window="LONDON_NY_OVERLAP",
    )
    ok, reason = preflight_1m_signal_check(
        spec.to_canonical_dict(),
        df,
        {},
        custom_strategy=_AlwaysDeadStrategy(),
        sample_days=30,
    )
    assert ok is False
    assert reason is not None
    assert reason.startswith("NO_SIGNALS:")
    assert "trigger+DSL filters fired 0" in reason


def test_pair_research_summary_includes_no_signals_reason(db_session):
    log_research_result(
        db_session,
        pair="GOLD#",
        family="ai_dsl_dead001",
        tf="M5",
        dsl_hash="deadbeef0001",
        pf=0.0,
        expectancy=0.0,
        max_dd=0.0,
        trades=0,
        verdict="NO_SIGNALS",
        fail_reason="NO_SIGNALS: trigger+DSL filters fired 0/1200 bars in 30d; relax thresholds",
    )
    summary = build_pair_research_summary(db_session, "GOLD#", limit=5, max_chars=600)
    assert "NO_SIGNALS" in summary
    assert "trigger+DSL filters fired 0" in summary
    assert len(summary) <= 600


def test_legacy_session_bug_rows_excluded_from_summary_and_hash_dedup(db_session):
    from backend.app.strategy_factory.research_memory import is_dsl_hash_tested

    log_research_result(
        db_session,
        pair="GOLD#",
        family="ai_dsl_legacy01",
        tf="M5",
        dsl_hash="legacyhash001",
        pf=0.0,
        expectancy=0.0,
        max_dd=0.0,
        trades=0,
        verdict="LEGACY_SESSION_BUG",
        fail_reason="LEGACY_SESSION_BUG",
    )
    assert is_dsl_hash_tested(db_session, "GOLD#", "M5", "legacyhash001") is False
    summary = build_pair_research_summary(db_session, "GOLD#", limit=10, max_chars=600)
    assert "legacyhash001" not in summary
    assert "LEGACY_SESSION_BUG" not in summary


def test_dsl_adapter_min_bars_scales_with_slow_ema():
    spec = SetupDSLSpec.model_validate(
        {
            "name": "Slow EMA Test",
            "symbol": "GOLD#",
            "signal_tf": "M15",
            "entry_type": "MARKET",
            "entry_trigger": {"kind": "EMA_CROSS", "fast_ema": 20, "slow_ema": 150},
            "filters": [],
            "sl_profile": {"atr_mult": 1.5},
            "tp_profile": {"tp1_r": 1.5, "tp2_r": 3.0},
            "session_window": "LONDON",
        }
    )
    adapter = DSLStrategyAdapter(spec)
    assert adapter.min_bars >= 170


def test_pattern_miner_sessions_match_canonical_infer_session_tag():
    from backend.app.ai_brain.learning.pattern_miner import CATEGORICAL_FEATURES
    from backend.app.core.instruments import infer_session_tag

    canonical = {
        infer_session_tag(datetime(2026, 12, 10, h, 30, tzinfo=timezone.utc))
        for h in range(24)
    }
    assert canonical.issubset(set(CATEGORICAL_FEATURES["session"]))


def test_factory_honors_strategy_sl_and_tp_parity():
    """With sl_mode=FIXED_R_FROM_INVALIDATION (buffer=0) and tp_mode=STRATEGY, worker honors exact SL/TP1/TP2."""
    from backend.app.execution.strategy_protocol import Signal
    from backend.app.strategy_factory.worker import evaluate_combination_window

    df = _make_45d_ohlcv()

    class _OneShotStrategy:
        id = "oneshot_parity"
        params_schema = {}
        min_bars = 65
        fired = False

        def signal(self, features, bars, params=None):
            if self.fired:
                return None
            self.fired = True
            d = next(iter(bars.values()))
            c = float(d["close"].iloc[-1])
            return Signal(
                direction="BUY",
                entry_type="MARKET",
                entry_price=c,
                invalidation_price=round(c - 10.0, 2),
                reason="parity_test",
                archetype="PACK",
                mode="SWING",
                strategy_id=self.id,
                metadata={"tp1": round(c + 15.0, 2), "tp2": round(c + 30.0, 2)},
            )

    spec = CombinationSpec(
        strategy_id="oneshot_parity",
        strategy_params={},
        symbol="GOLD#",
        signal_tf="H1",
        trigger_tf="H1",
        htf_filter="NONE",
        session_window="ALL",
        sl_rule={"sl_mode": "FIXED_R_FROM_INVALIDATION", "sl_buffer_atr": 0.0},
        tp_rule={"tp_mode": "STRATEGY", "tp1_r": 1.5, "tp2_r": 3.0, "partial_pct_at_tp1": 0},
        exit_profile={"trail_mode": "NONE", "be_trigger_r": 99.0, "partial_pct_at_tp1": 0, "weekend_triple_swap_exit": False},
    )
    res = evaluate_combination_window(
        combo_dict=spec.to_canonical_dict(),
        df=df,
        htf_dfs={},
        custom_strategy=_OneShotStrategy(),
        slippage_mult=0.0,
    )
    assert len(res["trades"]) == 1
    tr = res["trades"][0]
    assert abs((tr["entry_price"] - tr["sl"]) - 10.0) < 0.05
    assert abs((tr["tp1"] - tr["entry_price"]) - 15.0) < 0.05
    assert abs((tr["tp2"] - tr["entry_price"]) - 30.0) < 0.05


def test_coerce_defaults_strategy_tp_and_no_24h_stop_for_dsl_only():
    from backend.app.strategy_factory.strategy_generator import coerce_proposal_to_combination_spec

    dsl_spec, _, _ = coerce_proposal_to_combination_spec(
        {"strategy_id": "ai_dsl_abc1234567", "symbol": "GOLD#", "signal_tf": "H1"},
        fallback_symbol="GOLD#",
        fallback_setup="ai_dsl_abc1234567",
        fallback_tf="H1",
    )
    assert dsl_spec.sl_rule["sl_mode"] == "FIXED_R_FROM_INVALIDATION"
    assert dsl_spec.tp_rule["tp_mode"] == "STRATEGY"
    assert dsl_spec.exit_profile["weekend_triple_swap_exit"] is False

    builtin_spec, _, _ = coerce_proposal_to_combination_spec(
        {"strategy_id": "ema_pullback_v1", "symbol": "GOLD#", "signal_tf": "H1"},
        fallback_symbol="GOLD#",
        fallback_setup="ema_pullback_v1",
        fallback_tf="H1",
    )
    assert builtin_spec.sl_rule["sl_mode"] == "ATR_MULT"
    assert builtin_spec.tp_rule["tp_mode"] == "FIXED_R"
    assert builtin_spec.exit_profile["weekend_triple_swap_exit"] is True


def test_wallet_probation_tier_promote_and_retire(db_session):
    from decimal import Decimal
    from backend.app.db.models import Combination, TradeLedger
    c1 = Combination(combo_hash="prob_combo_hash_1", strategy_id="01_gold_m15_london_asian_breakout", symbol="GOLD#", signal_tf="M15", trigger_tf="M15")
    c2 = Combination(combo_hash="prob_combo_hash_2", strategy_id="crypto_volatility_squeeze_v1", symbol="GOLD#", signal_tf="H1", trigger_tf="H1")
    db_session.add_all([c1, c2])
    db_session.commit()
    db_session.refresh(c1)
    db_session.refresh(c2)

    from backend.app.strategy_factory.strategy_wallet import (
        add_probation_strategy_to_wallet,
        evaluate_wallet_demo_retirement,
        is_probation_eligible,
        serialize_wallet_row,
    )

    assert is_probation_eligible(wf_pf=1.27, wf_exp_r=0.16, wf_dd_pct=3.7, fail_reasons=["WF_OOS_CI_NOT_POSITIVE"]) is True
    assert is_probation_eligible(wf_pf=1.10, wf_exp_r=0.16, wf_dd_pct=3.7, fail_reasons=["WF_OOS_CI_NOT_POSITIVE"]) is False
    assert is_probation_eligible(wf_pf=1.27, wf_exp_r=0.16, wf_dd_pct=12.0, fail_reasons=["WF_OOS_CI_NOT_POSITIVE"]) is False

    w = add_probation_strategy_to_wallet(
        db_session,
        combination_id=c1.id,
        proposal_id=None,
        symbol="GOLD#",
        timeframe="M15",
        strategy_id="01_gold_m15_london_asian_breakout",
        dsl_hash="probation_test_hash_1",
        name="01_gold_m15_probation",
        spec_json="{}",
        pf=1.271,
        expectancy_r=0.160,
        max_dd_pct=3.71,
        trades=56,
    )
    ser = serialize_wallet_row(w)
    assert ser["status"] == "PROBATION"
    assert ser["demo_enabled"] is True
    assert ser["min_lot_only"] is True
    assert ser["max_open_trades"] == 1
    assert ser["live_enabled"] is False

    # 15 positive DEMO trades -> combined live+OOS CI > 0 -> auto-promote to DEMO_ACTIVE (still NEVER LIVE)
    for i in range(15):
        db_session.add(
            TradeLedger(
                account_type="DEMO",
                position_id=900001 + i,
                symbol="GOLD#",
                direction="BUY",
                mode="SCALP",
                status="CLOSED",
                lots=Decimal("0.01"),
                initial_lots=Decimal("0.01"),
                entry_price=Decimal("2600.0"),
                sl=Decimal("2590.0"),
                tp1=Decimal("2615.0"),
                tp2=Decimal("2630.0"),
                r_multiple=Decimal("0.80"),
                combination_id=c1.id,
            )
        )
    db_session.commit()
    res = evaluate_wallet_demo_retirement(db_session)
    assert res["promoted_count"] == 1
    db_session.refresh(w)
    assert w.status == "DEMO_ACTIVE"
    assert w.live_enabled is False

    # Separate PROBATION row with 20 losing DEMO trades -> auto-retire
    w2 = add_probation_strategy_to_wallet(
        db_session,
        combination_id=c2.id,
        proposal_id=None,
        symbol="GOLD#",
        timeframe="H1",
        strategy_id="crypto_volatility_squeeze_v1",
        dsl_hash="probation_test_hash_2",
        name="probation_loser",
        spec_json="{}",
        pf=1.26,
        expectancy_r=0.09,
        max_dd_pct=3.8,
        trades=106,
    )
    for i in range(20):
        db_session.add(
            TradeLedger(
                account_type="DEMO",
                position_id=900101 + i,
                symbol="GOLD#",
                direction="BUY",
                mode="SWING",
                status="CLOSED",
                lots=Decimal("0.01"),
                initial_lots=Decimal("0.01"),
                entry_price=Decimal("2600.0"),
                sl=Decimal("2590.0"),
                tp1=Decimal("2615.0"),
                tp2=Decimal("2630.0"),
                r_multiple=Decimal("-0.30"),
                combination_id=c2.id,
            )
        )
    db_session.commit()
    res2 = evaluate_wallet_demo_retirement(db_session)
    assert res2["retired_count"] == 1
    db_session.refresh(w2)
    assert w2.status == "RETIRED"
    assert w2.demo_enabled is False


def test_rr_floors_in_prompts_and_auto_repair():
    from backend.app.core.risk_engine import (
        MIN_TP1_RR_SCALP,
        MIN_TP1_RR_SWING,
        repair_rr_targets,
    )
    from backend.app.strategy_factory.strategy_generator import StrategyGenerator

    assert MIN_TP1_RR_SCALP == 1.15
    assert MIN_TP1_RR_SWING == 1.30

    tp1_sw, tp2_sw, rep_sw = repair_rr_targets(1.10, 1.50, "SWING")
    assert rep_sw is True
    assert tp1_sw >= MIN_TP1_RR_SWING + 0.15 - 1e-6
    assert tp2_sw >= 2.00 + 0.15 - 1e-6

    tp1_sc, tp2_sc, rep_sc = repair_rr_targets(1.00, 1.40, "SCALP")
    assert rep_sc is True
    assert tp1_sc >= MIN_TP1_RR_SCALP + 0.15 - 1e-6
    assert tp2_sc >= 1.80 + 0.15 - 1e-6

    tp1_ok, tp2_ok, rep_ok = repair_rr_targets(1.80, 3.00, "SWING")
    assert rep_ok is False
    assert (tp1_ok, tp2_ok) == (1.80, 3.00)

    gen = StrategyGenerator()
    p1 = gen._build_prompt(
        target_symbol="GOLD#",
        target_setup="liquidity_sweep_fvg_v1",
        target_tf="H1",
        context={"top_leaderboard": []},
        existing_hashes_count=0,
    )
    p2 = gen._build_new_setup_prompt(
        target_symbol="GOLD#",
        target_tf="H1",
        context={},
        existing_setups=[],
    )
    assert f"{MIN_TP1_RR_SCALP:.2f}" in p1 and f"{MIN_TP1_RR_SWING:.2f}" in p1
    assert f"{MIN_TP1_RR_SCALP:.2f}" in p2 and f"{MIN_TP1_RR_SWING:.2f}" in p2


def test_m1_trigger_funnel_diagnostics_and_htf_targets_passed(db_session, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    import pandas as pd
    from backend.app.ai_brain import m1_trigger_watcher as mtw
    from backend.app.db.models import TradePlan

    now = datetime.now(timezone.utc)
    plan = TradePlan(
        symbol="GOLD#",
        mode="SWING",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2600.0"),
        zone_high=Decimal("2610.0"),
        invalidation_price=Decimal("2590.0"),
        required_trigger_type="M1_ANY",
        htf_bias_consensus="BULLISH",
        expires_at_utc=now + timedelta(hours=6),
    )
    db_session.add(plan)
    db_session.commit()
    db_session.refresh(plan)

    # 20 bars: prior 5 highs at 2604.0, closed bar (-2) breaks above 2604.0 inside zone [2600, 2610] with strong bullish body
    times = [now - timedelta(minutes=20 - i) for i in range(20)]
    rows = []
    for i, t in enumerate(times):
        if i == 18:  # closed trigger bar
            rows.append({"time": t, "open": 2602.0, "high": 2608.0, "low": 2601.5, "close": 2607.5, "tick_volume": 100, "spread": 10})
        elif i == 19:  # forming bar
            rows.append({"time": t, "open": 2607.5, "high": 2608.0, "low": 2607.0, "close": 2607.6, "tick_volume": 20, "spread": 10})
        else:
            rows.append({"time": t, "open": 2602.0, "high": 2604.0, "low": 2601.0, "close": 2602.5, "tick_volume": 80, "spread": 10})
    df_m1 = pd.DataFrame(rows)

    ev = mtw.evaluate_m1_trigger(
        plan=plan,
        df_m1=df_m1,
        current_spread_points=10,
        max_spread_points=80,
        news_blackout_active=False,
        current_htf_bias="BULLISH",
        now_dt=now,
        exclude_forming=True,
    )
    assert ev["action"] == "TRIGGER"
    assert ev["diagnostics"]["in_zone"] is True
    assert ev["diagnostics"]["choch_ok"] is True
    assert ev["diagnostics"]["body_pct"] >= 0.50

    captured = {}

    def _fake_targets(**kwargs):
        captured["df_h1"] = kwargs.get("df_h1")
        captured["df_h4"] = kwargs.get("df_h4")
        return {
            "valid_target": True,
            "candidate_sl": 2595.0,
            "candidate_tp1": 2625.0,
            "candidate_tp2": 2645.0,
            "m15_atr_14": 5.0,
        }

    async def _fake_dispatch(**kwargs):
        captured["dispatched"] = True
        return {"status": "DISPATCHED", "dispatched": True}

    from backend.app.ai_brain import scheduler as sched_mod
    from backend.app.ai_brain import swing_structure_engine as sse
    monkeypatch.setattr(sse, "compute_short_horizon_targets", _fake_targets)
    monkeypatch.setattr(sse, "compute_htf_bias_consensus", lambda **kw: {"consensus": "BULLISH"})
    monkeypatch.setattr(sched_mod.scheduler, "validate_and_dispatch_plan", _fake_dispatch)

    df_h1 = df_m1.copy()
    df_h4 = df_m1.copy()
    watcher = mtw.M1TriggerWatcher()
    asyncio.run(
        watcher.check_armed_plans(
            db=db_session,
            custom_dfs_by_symbol={"GOLD#": {"M1": df_m1, "M15": df_m1, "H1": df_h1, "H4": df_h4, "D1": df_m1}},
        )
    )
    assert captured.get("df_h1") is df_h1
    assert captured.get("df_h4") is df_h4
    assert captured.get("dispatched") is True


def test_swing_blended_rr_passes_without_tp2_alone_blocking():
    from backend.app.core.risk_engine import MIN_BLENDED_RR_SWING, risk_engine

    assert MIN_BLENDED_RR_SWING == 1.50
    # SWING BUY: entry=100, sl=90 (dist=10), tp1=114.5 (net 1.45R >= 1.30R), tp2=117.0 (net 1.70R < 2.00R)
    # Blended = 0.70*1.45 + 0.30*1.70 = 1.525R >= 1.50R -> MUST PASS!
    ok, msg = risk_engine.validate_trade_geometry_and_rr(
        direction="BUY",
        entry=100.0,
        sl=90.0,
        tp1=114.5,
        tp2=117.0,
        current_spread_price=0.0,
        ltf_atr_14=5.0,
        mode="SWING",
        symbol="EURUSD#",
    )
    assert ok is True, msg

    # Blended = 0.70*1.35 + 0.30*1.50 = 1.395R < 1.50R -> MUST FAIL!
    ok2, msg2 = risk_engine.validate_trade_geometry_and_rr(
        direction="BUY",
        entry=100.0,
        sl=90.0,
        tp1=113.5,
        tp2=115.0,
        current_spread_price=0.0,
        ltf_atr_14=5.0,
        mode="SWING",
        symbol="EURUSD#",
    )
    assert ok2 is False and "Blended Expectancy R:R" in msg2


def test_dsl_unknown_key_auto_map_repair_and_prompt_allowlist():
    from backend.app.strategy_factory.setup_dsl import get_allowed_top_level_dsl_keys, normalize_dsl_setup
    from backend.app.strategy_factory.strategy_generator import StrategyGenerator

    raw = {
        "setup_name": "Gold Sweep Test",
        "setup_id": "gold_sweep_01",
        "version": "1.0",
        "execution_tf": "M1",
        "trade_mode": "SWING",
        "symbol": "GOLD#",
        "signal_tf": "H1",
        "session_window": "LONDON",
        "entry_trigger": {"kind": "SWEEP_RECLAIM", "lookback": 20, "wick_ratio_min": 0.4},
        "filters": [],
        "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.5},
        "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 70},
        "exit_profile": {"trail_mode": "ATR_CHANDELIER", "be_trigger_r": 0.8, "be_offset_r": 0.05, "chandelier_atr_mult": 2.2, "time_stop_bars": 0, "weekend_triple_swap_exit": False},
    }
    res = normalize_dsl_setup(raw)
    assert res.ok is True, res.error
    assert res.spec.name == "Gold Sweep Test"
    assert res.spec.mode == "SWING"

    gen = StrategyGenerator()
    p = gen._build_new_setup_prompt(target_symbol="GOLD#", target_tf="H1", context={}, existing_setups=[])
    assert "ALLOWED_TOP_KEYS ONLY:" in p
    for k in get_allowed_top_level_dsl_keys():
        assert k in p


def test_neutral_htf_blocks_both_modes_everywhere():
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    import pandas as pd
    from backend.app.ai_brain.m1_trigger_watcher import evaluate_m1_trigger
    from backend.app.ai_brain.swing_structure_engine import check_htf_counter_trend_gate
    from backend.app.ai_brain.scheduler import scheduler as sched
    from backend.app.db.models import TradePlan

    # 1. No trend, no trade: NEUTRAL blocks SWING exactly like SCALP (SWING used to pass at half risk)
    ok_sw, _ = check_htf_counter_trend_gate("GOLD#", "BUY", "NEUTRAL", mode="SWING")
    assert ok_sw is False
    ok_sc, _ = check_htf_counter_trend_gate("GOLD#", "BUY", "NEUTRAL", mode="SCALP")
    assert ok_sc is False
    ok_opp, _ = check_htf_counter_trend_gate("GOLD#", "BUY", "BEARISH", mode="SWING")
    assert ok_opp is False

    # 2. No Gemini call is spent on a NEUTRAL pair in either mode
    skip_sw, _ = sched.check_gemini_skip_policy("GOLD#", None, "NEUTRAL", dealing_range_pct=50.0, mode="SWING")
    skip_sc, _ = sched.check_gemini_skip_policy("GOLD#", None, "NEUTRAL", dealing_range_pct=50.0, mode="SCALP")
    assert skip_sw is True
    assert skip_sc is True

    # 3. An ARMED SWING plan is invalidated when the trend degrades to NEUTRAL, and triggers when it holds
    now = datetime.now(timezone.utc)
    plan = TradePlan(
        symbol="GOLD#",
        mode="SWING",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2600.0"),
        zone_high=Decimal("2610.0"),
        invalidation_price=Decimal("2590.0"),
        required_trigger_type="M1_ANY",
        htf_bias_consensus="NEUTRAL",
        expires_at_utc=now + timedelta(hours=6),
    )
    times = [now - timedelta(minutes=20 - i) for i in range(20)]
    rows = [
        {"time": t, "open": 2602.0, "high": 2608.0, "low": 2601.5, "close": 2607.5, "tick_volume": 100, "spread": 10}
        if i == 18
        else {"time": t, "open": 2602.0, "high": 2604.0, "low": 2601.0, "close": 2602.5, "tick_volume": 80, "spread": 10}
        for i, t in enumerate(times)
    ]
    for bias, expected in (("NEUTRAL", "INVALIDATED"), ("BULLISH", "TRIGGER")):
        ev = evaluate_m1_trigger(
            plan=plan,
            df_m1=pd.DataFrame(rows),
            current_spread_points=10,
            max_spread_points=80,
            news_blackout_active=False,
            current_htf_bias=bias,
            now_dt=now,
            exclude_forming=True,
        )
        assert ev["action"] == expected


def test_select_next_research_target_skips_dont_rule_cells_before_gemini(db_session):
    import json
    from backend.app.db.models import OperatorRule
    from backend.app.strategy_factory.research_scheduler import (
        _cell_is_fully_banned_by_dont_rules,
        select_next_research_target,
    )

    rule = OperatorRule(
        rule_type="DONT",
        active=True,
        scope_pair="BTCUSD#",
        scope_setup="liquidity_sweep_fvg_v1",
        scope_session="ALL",
        rule_text="Non Profitable",
        matcher_json=json.dumps({"rule_type": "DONT", "scope_pair": "BTCUSD#", "scope_setup": "liquidity_sweep_fvg_v1"}),
    )
    db_session.add(rule)
    db_session.commit()

    assert _cell_is_fully_banned_by_dont_rules("BTCUSD#", "liquidity_sweep_fvg_v1", [rule]) is True
    assert _cell_is_fully_banned_by_dont_rules("GOLD#", "liquidity_sweep_fvg_v1", [rule]) is False

    sym, setup, _, _, _ = select_next_research_target(
        db_session,
        pairs=["BTCUSD#", "GOLD#"],
        setups=["liquidity_sweep_fvg_v1"],
        timeframes=["M15"],
    )
    assert (sym, setup) == ("GOLD#", "liquidity_sweep_fvg_v1")


def test_wait_radar_plan_rechecks_dealing_range_spread_and_rr_at_trigger(db_session, request):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from backend.app.ai_brain.scheduler import scheduler
    from backend.app.db.models import AppSettings, MT5AccountProfile, TradeLedger, TradePlan, TradingPairBot

    st = db_session.query(AppSettings).filter_by(id=1).first()
    if st:
        st.execution_mode = "AUTO"
        st.active_account_type = "DEMO"
        db_session.commit()
    prof = db_session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
    if not prof:
        prof = MT5AccountProfile(account_type="DEMO", server_name="XMGlobal-MT5 10", login_id=1, last_equity=Decimal("5000.00"))
        db_session.add(prof)
    else:
        prof.last_equity = Decimal("5000.00")
    db_session.query(TradeLedger).filter(
        TradeLedger.symbol.in_(["GOLD#", "GOLD"]),
    ).delete(synchronize_session=False)
    db_session.commit()
    pb_gold = db_session.query(TradingPairBot).filter_by(symbol="GOLD#").first()
    if not pb_gold:
        db_session.add(TradingPairBot(symbol="GOLD#", asset_class="COMMODITIES", enabled=True, scalp_enabled=True, swing_enabled=True, digits=2, max_spread_points=50))
    else:
        pb_gold.enabled = True
        pb_gold.scalp_enabled = True
        pb_gold.swing_enabled = True
    db_session.commit()

    now = datetime.now(timezone.utc)
    plan = TradePlan(
        account_type="DEMO",
        symbol="GOLD#",
        mode="SWING",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2600.0"),
        zone_high=Decimal("2605.0"),
        invalidation_price=Decimal("2590.0"),
        required_trigger_type="M1_ANY",
        htf_bias_consensus="BULLISH",
        setup_archetype="NONE",
        expires_at_utc=now + timedelta(hours=4),
    )
    db_session.add(plan)
    db_session.commit()
    db_session.refresh(plan)

    # Session matrix is wall-clock dependent; this test isolates trigger-time dealing-range/spread/RR gates.
    from unittest.mock import patch
    session_ok = patch(
        "backend.app.ai_brain.gate_chain.check_session_compatibility",
        return_value={"allowed": True, "reason": "TEST_SESSION_OPEN"},
    )
    session_ok.start()
    request.addfinalizer(patch.stopall)  # a failure below must not leak the patches into other tests
    patch("backend.app.ai_brain.gate_chain.is_symbol_trading_open", return_value=True).start()  # weekend runs

    # 1. Dealing range > 85% MUST block BUY at trigger time (no bypass for WAIT+radar plans)
    r_dr = asyncio.run(
        scheduler.validate_and_dispatch_plan(
            plan=plan,
            entry_price=2602.0,
            sl=2590.0,
            tp1=2625.0,
            tp2=2640.0,
            spread_points=10,
            m15_atr_14=5.0,
            htf_bias_consensus="BULLISH",
            db=db_session,
            target_meta={"dealing_range_pct": 92.0},
            idempotency_key="test_dr_block_1",
        )
    )
    assert r_dr["dispatched"] is False
    assert r_dr["status"] == "BLOCKED_DEALING_RANGE"

    # 2. Excessive spread MUST still block at trigger time
    r_sp = asyncio.run(
        scheduler.validate_and_dispatch_plan(
            plan=plan,
            entry_price=2602.0,
            sl=2590.0,
            tp1=2625.0,
            tp2=2640.0,
            spread_points=999,
            m15_atr_14=5.0,
            htf_bias_consensus="BULLISH",
            db=db_session,
            target_meta={"dealing_range_pct": 50.0},
            idempotency_key="test_sp_block_1",
        )
    )
    assert r_sp["dispatched"] is False
    assert "SPREAD" in str(r_sp["status"]).upper() or "spread" in str(r_sp.get("reason", "")).lower()

    # 3. Poor R:R (< 1.30R SWING TP1) MUST still block at trigger time
    r_rr = asyncio.run(
        scheduler.validate_and_dispatch_plan(
            plan=plan,
            entry_price=2602.0,
            sl=2590.0,
            tp1=2610.0,  # 0.67R < 1.30R
            tp2=2612.0,
            spread_points=10,
            m15_atr_14=5.0,
            htf_bias_consensus="BULLISH",
            db=db_session,
            target_meta={"dealing_range_pct": 50.0},
            idempotency_key="test_rr_block_1",
        )
    )
    assert r_rr["dispatched"] is False
    assert "GEOMETRY" in str(r_rr["status"]).upper() or "R:R" in str(r_rr.get("reason", ""))
    patch.stopall()


def test_probation_pack_adapter_and_lifecycle_hydration(db_session):
    from backend.app.db.models import Combination, CombinationLifecycle
    from backend.app.strategy_factory.promotion_manager import _hydrate_strategy_pack_adapter
    from backend.app.strategy_factory.strategy_wallet import add_probation_strategy_to_wallet

    # Pack strategy 01_gold_m15_london_asian_breakout resolves cleanly for live evaluation
    adapter = _hydrate_strategy_pack_adapter("01_gold_m15_london_asian_breakout")
    assert adapter is not None
    assert adapter.id == "01_gold_m15_london_asian_breakout"

    # Adding PROBATION wallet row automatically activates CombinationLifecycle='PROBATION'
    c = Combination(
        combo_hash="prob_live_lc_test_1",
        strategy_id="01_gold_m15_london_asian_breakout",
        params_json="{}",
        entry_rule_json="{}",
        sl_rule_json="{}",
        tp_rule_json="{}",
        exit_profile_json="{}",
        regime_filter_json="{}",
        symbol="GOLD#",
        signal_tf="M15",
        trigger_tf="M15",
    )
    db_session.add(c)
    db_session.commit()
    db_session.refresh(c)
    add_probation_strategy_to_wallet(
        db_session,
        combination_id=c.id,
        proposal_id=None,
        symbol="GOLD#",
        timeframe="M15",
        strategy_id="01_gold_m15_london_asian_breakout",
        dsl_hash="prob_live_lc_hash_1",
        name="01_gold_live_test",
        spec_json="{}",
        pf=1.27,
        expectancy_r=0.16,
        max_dd_pct=3.71,
        trades=56,
    )
    lc = db_session.query(CombinationLifecycle).filter_by(combination_id=c.id).first()
    assert lc is not None and lc.status == "PROBATION"


def test_disabled_pair_blocked_in_scanner_dispatch_and_watcher(db_session):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from backend.app.ai_brain.m1_trigger_watcher import M1TriggerWatcher
    from backend.app.ai_brain.scheduler import scheduler
    from backend.app.db.models import AppSettings, TradePlan, TradingPairBot

    st = db_session.query(AppSettings).filter_by(id=1).first()
    if st:
        st.execution_mode = "AUTO"
        st.active_account_type = "DEMO"
        db_session.commit()

    pb = db_session.query(TradingPairBot).filter_by(symbol="SOLUSD#").first()
    if not pb:
        pb = TradingPairBot(symbol="SOLUSD#", asset_class="CRYPTO", enabled=False, scalp_enabled=False, swing_enabled=False, digits=2)
        db_session.add(pb)
    else:
        pb.enabled = False
        pb.scalp_enabled = False
        pb.swing_enabled = False
    db_session.commit()

    # 1. Scanner skips disabled pair (returns None, 0 LLM calls)
    res_scan = asyncio.run(scheduler.execute_pair_scan("SOLUSD#", db=db_session))
    assert res_scan is None

    # 2. Dispatch rejects disabled pair
    now = datetime.now(timezone.utc)
    plan = TradePlan(
        account_type="DEMO",
        symbol="SOLUSD#",
        mode="SWING",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("55.0"),
        zone_high=Decimal("56.0"),
        invalidation_price=Decimal("54.0"),
        required_trigger_type="M1_ANY",
        htf_bias_consensus="BULLISH",
        expires_at_utc=now + timedelta(hours=2),
    )
    db_session.add(plan)
    db_session.commit()
    db_session.refresh(plan)

    res_disp = asyncio.run(
        scheduler.validate_and_dispatch_plan(
            plan=plan,
            entry_price=55.5,
            sl=54.0,
            tp1=58.0,
            tp2=60.0,
            spread_points=10,
            m15_atr_14=1.0,
            htf_bias_consensus="BULLISH",
            db=db_session,
            idempotency_key="test_sol_disabled_1",
        )
    )
    assert res_disp["dispatched"] is False and res_disp["status"] == "PAIR_DISABLED"

    # 3. M1TriggerWatcher cancels armed plan for disabled pair
    watcher = M1TriggerWatcher()
    outcomes = asyncio.run(watcher.check_armed_plans(db=db_session))
    db_session.refresh(plan)
    assert plan.status == "CANCELLED"
    assert any(o["plan_id"] == plan.id and o["status"] == "CANCELLED" for o in outcomes)


def test_probation_wallet_restores_latest_lifecycle_row(db_session):
    """A later REJECTED lifecycle must not hide a PROBATION wallet strategy from live evaluation."""
    from backend.app.db.models import Combination, CombinationLifecycle, StrategyWallet
    from backend.app.strategy_factory.promotion_manager import get_combination_status
    from backend.app.strategy_factory.strategy_wallet import sync_probation_wallet_lifecycles

    combo = Combination(
        combo_hash="prob_latest_hash",
        strategy_id="crypto_volatility_squeeze_v1",
        params_json="{}",
        symbol="GOLD#",
        signal_tf="H1",
        trigger_tf="H1",
        entry_rule_json="{}",
        sl_rule_json="{}",
        tp_rule_json="{}",
        exit_profile_json="{}",
    )
    db_session.add(combo)
    db_session.commit()
    db_session.refresh(combo)
    db_session.add(CombinationLifecycle(combination_id=combo.id, status="PROBATION", reason="wallet"))
    db_session.add(CombinationLifecycle(combination_id=combo.id, status="REJECTED", reason="retest"))
    db_session.add(
        StrategyWallet(
            combination_id=combo.id,
            symbol="GOLD#",
            timeframe="H1",
            strategy_id="crypto_volatility_squeeze_v1",
            dsl_hash="prob_latest_hash",
            name="probation_latest",
            spec_json="{}",
            status="PROBATION",
            demo_enabled=True,
        )
    )
    db_session.commit()
    assert get_combination_status(db_session, combo.id) == "REJECTED"
    sync_probation_wallet_lifecycles(db_session, symbol="GOLD#")
    assert get_combination_status(db_session, combo.id) == "PROBATION"


def test_strategy_pack_adapter_accepts_live_signal_signature():
    """PROBATION pack strategies must accept signal(features, bars, params) and honor evaluate()['signal']."""
    from backend.app.strategy_factory.promotion_manager import _hydrate_strategy_pack_adapter

    adapter = _hydrate_strategy_pack_adapter("01_gold_m15_london_asian_breakout")
    assert adapter is not None

    idx = pd.date_range("2026-12-16 00:00", periods=280, freq="15min", tz="UTC")
    close = np.linspace(2600.0, 2620.0, len(idx))
    df = pd.DataFrame(
        {
            "time": idx,
            "open": close,
            "high": close + 1.5,
            "low": close - 1.5,
            "close": close,
            "tick_volume": 100,
            "spread": 20,
        }
    )
    # Outside the London window the pack returns no setup; the call itself must not raise.
    sig = adapter.signal({"symbol": "GOLD#", "spread_points": 20}, {"M15": df}, {})
    assert sig is None or sig.direction in ("BUY", "SELL")





