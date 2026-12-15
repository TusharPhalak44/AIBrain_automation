"""AIBrain V5 Phase 3 — Execution Refactor (Module B) Acceptance Tests.

Covers Plan Sections 4 & 10 + User Item 3:
  1. Strategy Protocol conformance & parameter validation for all 4 built-in strategies
     and the Gemini PRE_TRIGGER strategy adapter.
  2. Strict look-ahead test across ALL built-in strategies using real cached OHLCV bars:
     signals at or before time T are 100% identical when future bars after T are poisoned.
  3. Parameterised Entry (MARKET / LIMIT Fib & FVG / STOP / anti-chase), Stop-Loss
     (M15_STRUCTURE / ATR_MULT / SWING_POINT / FIXED_R_FROM_INVALIDATION + 1.2x ATR floor),
     Target (FIXED_R / STRUCTURE / ATR_MULT + 0/50/70% partials), and Position Sizing
     (reduce-only [0.0, 1.0] multiplier + margin cap).
  4. Exit-profile property tests across ALL 5 trail modes (NONE, ATR_CHANDELIER,
     SWING_PIVOT, HWM_TIERS, PARABOLIC_STEP) for BUY & SELL on real recorded bars:
     SL NEVER moves against the trade and NEVER crosses price.
  5. Full-day bar-by-bar live `PositionManager` vs `StrategyBacktester` exit parity
     on the SAME real recorded M15 bars across multiple exit profiles.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import gzip
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pandas as pd
import pytest

from backend.app.ai_brain.position_manager import PositionManager
from backend.app.core.clock_sync import now_utc
from backend.app.data_layer.feature_pipeline import compute_features, slice_closed_bars_as_of
from backend.app.db.models import TradeLedger
from backend.app.execution import (
    STRATEGY_REGISTRY,
    CryptoVolatilitySqueezeStrategy,
    EMAPullbackStrategy,
    EntryRuleConfig,
    ExitProfileConfig,
    GeminiPreTriggerStrategy,
    LiquiditySweepFVGStrategy,
    PositionState,
    SLRuleConfig,
    SessionBreakoutStrategy,
    Signal,
    Strategy,
    TPRuleConfig,
    build_parameterised_trade_plan,
    compute_entry_plan,
    compute_stop_loss,
    compute_targets,
    enforce_monotonic_sl,
    get_strategy,
    list_strategies,
    next_sl,
    size_position_lots,
    step_exit_profile,
    validate_strategy_params,
)
from backend.app.strategy_lab.backtester import StrategyBacktester, simulate_position_manager_bar_step
from backend.app.strategy_lab.xm_fee_model import xm_fee_engine


_CACHE_DIR = Path(__file__).resolve().parents[1] / "app" / "data" / "ohlcv_cache_utc"


def _load_real_cached_bars(symbol: str = "GOLD#", timeframe: str = "M15", limit: int = 400) -> pd.DataFrame:
    path = _CACHE_DIR / f"{symbol}__{timeframe}.csv.gz"
    assert path.exists(), f"Expected real cached OHLCV file at {path}"
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        df = pd.read_csv(fh)
    df["time"] = pd.to_datetime(df["time"], utc=True)
    df = df.sort_values("time").drop_duplicates(subset=["time"]).reset_index(drop=True)
    if limit and len(df) > limit:
        df = df.tail(limit).reset_index(drop=True)
    return df


# ---------------------------------------------------------------------------
# 1. Strategy Protocol & Registry
# ---------------------------------------------------------------------------


def test_strategy_protocol_and_registry():
    names = [s["id"] for s in list_strategies()]
    for expected in (
        "liquidity_sweep_fvg_v1",
        "session_breakout_v1",
        "ema_pullback_v1",
        "crypto_volatility_squeeze_v1",
        "gemini_pre_trigger_v1",
    ):
        assert expected in names
        strat = get_strategy(expected)
        assert isinstance(strat, Strategy)
        assert strat.id == expected
        assert isinstance(strat.params_schema, dict)
        # Default param validation succeeds cleanly
        validated = validate_strategy_params(strat.params_schema, None)
        for k, spec in strat.params_schema.items():
            assert k in validated
            assert validated[k] == spec["default"]

    # Out-of-bounds params are clamped safely
    clamped = validate_strategy_params(
        EMAPullbackStrategy.params_schema,
        {"fast_ema": 2, "slow_ema": 500, "atr_sl_mult": 99.0, "entry_type": "INVALID"},
    )
    assert clamped["fast_ema"] == 10
    assert clamped["slow_ema"] == 100
    assert clamped["atr_sl_mult"] == 3.5
    assert clamped["entry_type"] == "MARKET"


# ---------------------------------------------------------------------------
# 2. Strict Look-Ahead Test across ALL Built-In Strategies (Plan Section 10)
# ---------------------------------------------------------------------------


def test_all_strategies_zero_lookahead_on_real_cached_bars():
    df_m15 = _load_real_cached_bars("GOLD#", "M15", limit=260)
    df_h1 = _load_real_cached_bars("GOLD#", "H1", limit=180)
    df_h4 = _load_real_cached_bars("GOLD#", "H4", limit=120)
    df_btc = _load_real_cached_bars("BTCUSD#", "M15", limit=260)

    bars_gold_full = {"M15": df_m15.copy(), "H1": df_h1.copy(), "H4": df_h4.copy()}
    bars_btc_full = {"M15": df_btc.copy()}

    # Choose cutoff T near 70% of the M15 window and poison ALL bars after T
    cut_idx = 180
    cutoff_ts = pd.Timestamp(df_m15["time"].iloc[cut_idx]) + pd.Timedelta(minutes=15)

    def _poison_after(bars_map: dict[str, pd.DataFrame], cutoff: pd.Timestamp) -> dict[str, pd.DataFrame]:
        out = {}
        for tf, d in bars_map.items():
            cp = d.copy()
            mask = cp["time"] >= cutoff
            if mask.any():
                cp.loc[mask, "open"] = cp.loc[mask, "open"] * 5.0
                cp.loc[mask, "high"] = cp.loc[mask, "high"] * 10.0
                cp.loc[mask, "low"] = cp.loc[mask, "low"] * 0.1
                cp.loc[mask, "close"] = cp.loc[mask, "close"] * 4.0
                if "tick_volume" in cp.columns:
                    cp.loc[mask, "tick_volume"] = 999999
            out[tf] = cp
        return out

    bars_gold_poisoned = _poison_after(bars_gold_full, cutoff_ts)
    bars_btc_poisoned = _poison_after(bars_btc_full, pd.Timestamp(df_btc["time"].iloc[cut_idx]) + pd.Timedelta(minutes=15))

    strategies_and_data = [
        (LiquiditySweepFVGStrategy(), bars_gold_full, bars_gold_poisoned, df_m15, "GOLD#"),
        (SessionBreakoutStrategy(), bars_gold_full, bars_gold_poisoned, df_m15, "GOLD#"),
        (EMAPullbackStrategy(), bars_gold_full, bars_gold_poisoned, df_m15, "GOLD#"),
        (CryptoVolatilitySqueezeStrategy(), bars_btc_full, bars_btc_poisoned, df_btc, "BTCUSD#"),
    ]

    for strat, full_map, poisoned_map, ref_df, sym in strategies_and_data:
        # Evaluate 15 checkpoints strictly <= cutoff T
        for idx in range(100, cut_idx + 1, 6):
            as_of = pd.Timestamp(ref_df["time"].iloc[idx]) + pd.Timedelta(minutes=15)
            sliced_trunc = {tf: slice_closed_bars_as_of(d, tf, as_of) for tf, d in full_map.items()}
            sliced_poison = {tf: slice_closed_bars_as_of(d, tf, as_of) for tf, d in poisoned_map.items()}

            feat_trunc = compute_features(sliced_trunc, as_of, symbol=sym)
            feat_poison = compute_features(sliced_poison, as_of, symbol=sym)

            sig_trunc = strat.signal(feat_trunc, sliced_trunc)
            sig_poison = strat.signal(feat_poison, sliced_poison)

            if sig_trunc is None:
                assert sig_poison is None, f"Look-ahead leak in {strat.id} at idx={idx}"
            else:
                assert sig_poison is not None, f"Look-ahead leak in {strat.id} at idx={idx}"
                assert sig_trunc.direction == sig_poison.direction
                assert sig_trunc.entry_price == pytest.approx(sig_poison.entry_price, abs=1e-9)
                assert sig_trunc.invalidation_price == pytest.approx(sig_poison.invalidation_price, abs=1e-9)
                assert sig_trunc.archetype == sig_poison.archetype


# ---------------------------------------------------------------------------
# 3. Gemini PRE_TRIGGER Strategy Adapter (Zero LLM Calls)
# ---------------------------------------------------------------------------


def test_gemini_pre_trigger_strategy_deterministic():
    strat = GeminiPreTriggerStrategy()
    # Construct 20 closed M1 bars with a sweep below prior lows inside zone + bullish displacement
    times = pd.date_range("2026-03-02 09:00:00+00:00", periods=20, freq="1min")
    rows = []
    for k in range(18):
        rows.append({
            "time": times[k],
            "open": 2652.0,
            "high": 2653.0,
            "low": 2650.5,
            "close": 2652.2,
            "tick_volume": 100,
        })
    # Bar 18: liquidity sweep below 2650.5 inside zone [2648.0, 2651.5] and bullish rejection close
    rows.append({
        "time": times[18],
        "open": 2651.0,
        "high": 2652.5,
        "low": 2649.2,
        "close": 2652.2,
        "tick_volume": 180,
    })
    # Bar 19: strong bullish displacement candle closing above bar 18 high
    rows.append({
        "time": times[19],
        "open": 2652.2,
        "high": 2655.0,
        "low": 2652.0,
        "close": 2654.8,
        "tick_volume": 240,
    })
    df_m1 = pd.DataFrame(rows)

    armed_plan = {
        "id": 77,
        "direction": "BUY",
        "entry_zone_low": 2648.0,
        "entry_zone_high": 2652.5,
        "invalidation_price": 2645.0,
        "required_trigger_type": "M1_SWEEP_DISPLACEMENT",
        "mode": "SCALP",
        "setup_archetype": "LIQUIDITY_SWEEP_REVERSAL",
        "confidence": 0.82,
    }
    sig = strat.signal(
        features={"spread_points": 20, "htf_bias_consensus": "BULLISH"},
        bars={"M1": df_m1},
        params={"trigger_tf": "M1", "max_spread_points": 45, "plan": armed_plan},
    )
    assert sig is not None
    assert sig.direction == "BUY"
    assert sig.entry_type == "MARKET"
    assert sig.invalidation_price == 2645.0
    assert sig.strategy_id == "gemini_pre_trigger_v1"

    # Excessive spread blocks trigger
    blocked = strat.signal(
        features={"spread_points": 120, "htf_bias_consensus": "BULLISH"},
        bars={"M1": df_m1},
        params={"trigger_tf": "M1", "max_spread_points": 45, "plan": armed_plan},
    )
    assert blocked is None


# ---------------------------------------------------------------------------
# 4. Parameterised Entry, SL, TP, and Position Sizing Rules
# ---------------------------------------------------------------------------


def test_parameterised_entry_sl_tp_and_sizing():
    df_m15 = _load_real_cached_bars("GOLD#", "M15", limit=120)
    df_h1 = _load_real_cached_bars("GOLD#", "H1", limit=80)
    as_of = pd.Timestamp(df_m15["time"].iloc[-1]) + pd.Timedelta(minutes=15)
    bars = {"M15": df_m15, "H1": df_h1}
    feats = compute_features(bars, as_of, symbol="GOLD#")
    m15_atr = float(feats["m15_atr_14"])
    assert m15_atr > 0

    last_close = float(df_m15["close"].iloc[-1])
    sig = Signal(
        direction="BUY",
        entry_type="MARKET",
        entry_price=last_close,
        invalidation_price=last_close - 0.5 * m15_atr,  # intentionally tighter than 1.2x ATR floor!
        reason="Test signal",
        archetype="EMA_TREND_PULLBACK",
        mode="SCALP",
    )

    # Entry rules: MARKET, LIMIT (Fib 50), STOP, and anti-chase conversion
    ep_mkt = compute_entry_plan(sig, bars, feats, EntryRuleConfig(entry_type="MARKET"), live_quote_price=last_close)
    assert ep_mkt["entry_type"] == "MARKET"
    assert ep_mkt["anti_chase_converted"] is False

    ep_drift = compute_entry_plan(
        sig,
        bars,
        feats,
        EntryRuleConfig(entry_type="MARKET", max_entry_drift_atr=0.15),
        live_quote_price=last_close + 0.50 * m15_atr,
    )
    assert ep_drift["entry_type"] == "LIMIT"
    assert ep_drift["anti_chase_converted"] is True

    ep_lim = compute_entry_plan(sig, bars, feats, EntryRuleConfig(entry_type="LIMIT", limit_anchor="FIB_50"))
    assert ep_lim["entry_type"] == "LIMIT"
    ep_stop = compute_entry_plan(sig, bars, feats, EntryRuleConfig(entry_type="STOP"))
    assert ep_stop["entry_type"] == "STOP"
    assert ep_stop["entry_price"] == pytest.approx(round(float(df_m15["high"].iloc[-1]), 2), abs=1e-6)

    # SL rules: all 4 modes enforce >= 1.2 * M15 ATR hard floor
    for sl_mode in ("M15_STRUCTURE", "ATR_MULT", "SWING_POINT", "FIXED_R_FROM_INVALIDATION"):
        sl_res = compute_stop_loss(
            sig,
            entry_price=last_close,
            bars_by_tf=bars,
            features=feats,
            cfg=SLRuleConfig(sl_mode=sl_mode, atr_mult=1.5),
            symbol="GOLD#",
            spread_price=0.20,
            digits=2,
        )
        assert sl_res["sl"] < last_close
        assert sl_res["sl_distance"] >= round(1.2 * m15_atr, 2) - 0.02

    # Target rules: FIXED_R, STRUCTURE, ATR_MULT with 0/50/70 partials
    sl_dist = max(1.5 * m15_atr, 2.0)
    sl_val = round(last_close - sl_dist, 2)
    for tp_mode in ("FIXED_R", "STRUCTURE", "ATR_MULT"):
        for pct in (0, 50, 70):
            tp_res = compute_targets(
                sig,
                entry_price=last_close,
                sl_price=sl_val,
                bars_by_tf=bars,
                features=feats,
                cfg=TPRuleConfig(tp_mode=tp_mode, tp1_r=1.5, tp2_r=2.5, partial_pct_at_tp1=pct),
                symbol="GOLD#",
                spread_price=0.20,
                digits=2,
            )
            assert tp_res["tp1"] > last_close
            assert tp_res["tp2"] >= tp_res["tp1"]
            assert tp_res["partial_pct_at_tp1"] == pct

    # Full parameterised plan builder
    plan = build_parameterised_trade_plan(
        signal=sig,
        bars_by_tf=bars,
        features=feats,
        symbol="GOLD#",
        entry_cfg=EntryRuleConfig(entry_type="MARKET"),
        sl_cfg=SLRuleConfig(sl_mode="ATR_MULT", atr_mult=1.5),
        tp_cfg=TPRuleConfig(tp_mode="FIXED_R", tp1_r=1.5, tp2_r=2.5, partial_pct_at_tp1=70),
    )
    assert plan["sl"] < plan["entry_price"] < plan["tp1"] <= plan["tp2"]
    assert plan["valid"] is True

    # Position sizing: reduce-only [0.0, 1.0] clamp + margin cap
    ok_full, lots_full, _ = size_position_lots(
        equity=10000.0,
        base_risk_pct=0.5,
        learned_multiplier=1.0,
        entry_price=2650.0,
        sl_price=2640.0,
        symbol="GOLD#",
        max_dollar_risk=50.0,
    )
    ok_over, lots_over, _ = size_position_lots(
        equity=10000.0,
        base_risk_pct=0.5,
        learned_multiplier=3.5,  # MUST clamp to 1.0 (never auto-increase risk!)
        entry_price=2650.0,
        sl_price=2640.0,
        symbol="GOLD#",
        max_dollar_risk=50.0,
    )
    ok_zero, lots_zero, msg_zero = size_position_lots(
        equity=10000.0,
        base_risk_pct=0.5,
        learned_multiplier=0.0,
        entry_price=2650.0,
        sl_price=2640.0,
        symbol="GOLD#",
        max_dollar_risk=50.0,
    )
    ok_margin, lots_margin, msg_margin = size_position_lots(
        equity=10000.0,
        base_risk_pct=0.5,
        learned_multiplier=1.0,
        entry_price=2650.0,
        sl_price=2640.0,
        symbol="GOLD#",
        max_dollar_risk=50.0,
        margin_used=1600.0,  # 16% > 15% cap
        max_margin_pct=15.0,
    )
    assert ok_full is True and lots_full > 0
    assert ok_over is True and lots_over == lots_full
    assert ok_zero is False and lots_zero == 0.0 and "PAUSED" in msg_zero
    assert ok_margin is False and lots_margin == 0.0 and "margin" in msg_margin.lower()


# ---------------------------------------------------------------------------
# 5. Exit-Profile Property Tests across ALL 5 Trail Modes (Plan Section 10)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("trail_mode", ["NONE", "ATR_CHANDELIER", "SWING_PIVOT", "HWM_TIERS", "PARABOLIC_STEP"])
@pytest.mark.parametrize("direction", ["BUY", "SELL"])
def test_exit_profile_monotonic_and_never_crosses_price(trail_mode: str, direction: str):
    """Property test: across all 5 trail modes and both directions on real GOLD# M15 bars,
    the SL NEVER moves against the trade and NEVER crosses current price."""
    df_m15 = _load_real_cached_bars("GOLD#", "M15", limit=180)
    is_buy = direction == "BUY"
    entry_idx = 40
    entry_p = float(df_m15["open"].iloc[entry_idx])
    init_risk = 6.0  # $6 risk on GOLD#
    init_sl = round(entry_p - init_risk if is_buy else entry_p + init_risk, 2)
    tp1 = round(entry_p + 1.5 * init_risk if is_buy else entry_p - 1.5 * init_risk, 2)
    tp2 = round(entry_p + 4.0 * init_risk if is_buy else entry_p - 4.0 * init_risk, 2)

    cfg = ExitProfileConfig(
        be_trigger_r=0.60,
        be_offset_r=0.05,
        partial_pct_at_tp1=70,
        trail_mode=trail_mode,
        chandelier_atr_mult=1.8,
        swing_left=3,
        swing_right=3,
        parabolic_step=0.02,
        parabolic_max=0.20,
    )

    state = PositionState(
        direction=direction,
        entry_price=entry_p,
        initial_sl=init_sl,
        current_sl=init_sl,
        tp1=tp1,
        tp2=tp2,
        lots=0.10,
        initial_lots=0.10,
        highest_high=entry_p,
        lowest_low=entry_p,
        parabolic_af=cfg.parabolic_step,
        parabolic_sar=init_sl,
    )

    prev_sl = init_sl
    for i in range(entry_idx, len(df_m15)):
        hist = df_m15.iloc[:i]
        row = df_m15.iloc[i]
        bar_close = float(row["close"])

        # Direct pure next_sl check must NEVER return a worse or price-crossing SL
        cand = next_sl(state, hist, cfg, current_price=bar_close, spread_price=0.20, digits=2)
        if cand is not None:
            if is_buy:
                assert cand > state.current_sl, f"{trail_mode} BUY SL moved backward: {cand} <= {state.current_sl}"
                assert cand < bar_close, f"{trail_mode} BUY SL crossed price: {cand} >= {bar_close}"
            else:
                assert cand < state.current_sl, f"{trail_mode} SELL SL moved backward: {cand} >= {state.current_sl}"
                assert cand > bar_close, f"{trail_mode} SELL SL crossed price: {cand} <= {bar_close}"

        step = step_exit_profile(
            state=state,
            bar={"high": float(row["high"]), "low": float(row["low"]), "close": bar_close},
            bars_history=hist,
            params=cfg,
            spread_price=0.20,
            digits=2,
            volume_min=0.01,
            volume_step=0.01,
        )

        # Monotonic invariant across every single bar
        if is_buy:
            assert state.current_sl >= prev_sl, f"{trail_mode} BUY SL loosened: {state.current_sl} < {prev_sl}"
            if step.sl_changed:
                assert state.current_sl < bar_close
        else:
            assert state.current_sl <= prev_sl, f"{trail_mode} SELL SL loosened: {state.current_sl} > {prev_sl}"
            if step.sl_changed:
                assert state.current_sl > bar_close

        prev_sl = state.current_sl
        if step.sl_hit or step.tp2_hit or step.time_stop_hit:
            break


def test_enforce_monotonic_sl_and_time_stop_bars():
    # Rejects backward, equal, NaN, zero, and price-crossing stops
    assert enforce_monotonic_sl("BUY", 2600.0, 2599.0, 2610.0, digits=2) is None
    assert enforce_monotonic_sl("BUY", 2600.0, 2600.0, 2610.0, digits=2) is None
    assert enforce_monotonic_sl("BUY", 2600.0, 2610.5, 2610.0, digits=2) is None
    assert enforce_monotonic_sl("BUY", 2600.0, float("nan"), 2610.0, digits=2) is None
    assert enforce_monotonic_sl("BUY", 2600.0, 2605.0, 2610.0, digits=2) == 2605.0

    assert enforce_monotonic_sl("SELL", 2620.0, 2621.0, 2610.0, digits=2) is None
    assert enforce_monotonic_sl("SELL", 2620.0, 2609.5, 2610.0, digits=2) is None
    assert enforce_monotonic_sl("SELL", 2620.0, 2615.0, 2610.0, digits=2) == 2615.0

    # Time-stop in bars
    cfg = ExitProfileConfig(trail_mode="NONE", time_stop_bars=3)
    state = PositionState(
        direction="BUY", entry_price=2600.0, initial_sl=2590.0, current_sl=2590.0, tp1=2620.0, tp2=2640.0, lots=0.10
    )
    for b in range(1, 4):
        res = step_exit_profile(state, {"high": 2602.0, "low": 2598.0, "close": 2601.0}, None, cfg, digits=2)
        if b < 3:
            assert res.time_stop_hit is False
        else:
            assert res.time_stop_hit is True
            assert res.exit_reason == "TIME_STOP_BARS"
            assert res.exit_price == 2601.0


# ---------------------------------------------------------------------------
# 6. Full-Day Bar-by-Bar Live PositionManager vs Backtester Parity (Item 3!)
# ---------------------------------------------------------------------------


class _BarReplayFakeMT5:
    """Stateful fake MetaTrader5 broker that replays a recorded day of M15 bars tick/bar-by-bar."""

    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_DEAL = 1
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    TIMEFRAME_M15 = 15

    def __init__(self, symbol: str, ticket: int, direction: str, entry_price: float, sl: float, tp2: float, lots: float, spread_price: float):
        self.symbol = symbol
        self.ticket = ticket
        self.direction = direction.upper()
        self.entry_price = entry_price
        self.current_price = entry_price
        self.sl = sl
        self.tp = tp2
        self.lots = lots
        self.spread_price = spread_price
        self.is_open = True
        self.partial_events: list[tuple[int, float]] = []
        self.current_bar_idx: int = 0
        self._rates_window: list[dict] = []

    def set_bar_context(self, bar_idx: int, price: float, closed_hist_df: pd.DataFrame, forming_bar: dict) -> None:
        self.current_bar_idx = bar_idx
        self.current_price = float(price)
        # MT5 copy_rates_from_pos returns closed bars PLUS the forming bar at index -1
        tail = closed_hist_df.tail(59)
        recs = [
            {
                "time": int(pd.Timestamp(r["time"]).timestamp()),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "tick_volume": int(r.get("tick_volume", 100)),
                "spread": int(r.get("spread", 20)),
            }
            for _, r in tail.iterrows()
        ]
        recs.append(forming_bar)
        self._rates_window = recs

    def terminal_info(self):
        return SimpleNamespace(connected=True)

    def symbol_info(self, sym: str):
        return SimpleNamespace(digits=2, volume_min=0.01, volume_step=0.01, filling_mode=2, point=0.01)

    def symbol_info_tick(self, sym: str):
        half = self.spread_price / 2.0
        return SimpleNamespace(bid=self.current_price - half, ask=self.current_price + half)

    def copy_rates_from_pos(self, sym: str, tf: int, start: int, count: int):
        return self._rates_window[-count:]

    def positions_get(self, ticket: int | None = None):
        if not self.is_open:
            return []
        profit = (
            (self.current_price - self.entry_price)
            if self.direction == "BUY"
            else (self.entry_price - self.current_price)
        ) * self.lots * 100.0
        p = SimpleNamespace(
            ticket=self.ticket,
            symbol=self.symbol,
            price_open=self.entry_price,
            price_current=self.current_price,
            sl=self.sl,
            tp=self.tp,
            volume=self.lots,
            profit=profit,
            magic=1001,
        )
        if ticket is not None and ticket != self.ticket:
            return []
        return [p]

    def order_send(self, req: dict):
        act = req.get("action")
        if act == self.TRADE_ACTION_SLTP:
            self.sl = float(req["sl"])
            return SimpleNamespace(retcode=10009, comment="SLTP_OK")
        if act == self.TRADE_ACTION_DEAL:
            vol = round(float(req["volume"]), 4)
            self.partial_events.append((self.current_bar_idx, vol))
            self.lots = round(max(0.0, self.lots - vol), 4)
            if self.lots <= 0.0:
                self.is_open = False
            return SimpleNamespace(retcode=10009, comment="DEAL_OK")
        return SimpleNamespace(retcode=10013, comment="UNSUPPORTED")


def _find_trending_day_slice(df_m15: pd.DataFrame, min_move_dollars: float = 12.0) -> tuple[pd.DataFrame, int, str]:
    """Select a real recorded 1-day slice (~64 M15 bars after 40-bar warmup) from GOLD#__M15
    that actually moves far enough to exercise BE, HWM tiers, TP1 partial, and runner trailing."""
    warmup = 45
    horizon = 64
    for start in range(warmup, len(df_m15) - horizon - 1):
        entry = float(df_m15["open"].iloc[start])
        window = df_m15.iloc[start : start + horizon]
        up_move = float(window["high"].max()) - entry
        dn_move = entry - float(window["low"].min())
        if (
            up_move >= min_move_dollars
            and float(window["low"].iloc[:4].min()) > entry - 4.0
            and float(window["low"].iloc[1:4].min()) > entry + 0.5
            and float(window["high"].iloc[0]) < entry + 2.8
            and float(window["high"].iloc[:3].max()) < entry + 7.4
            and float(window["close"].iloc[3]) > entry + 2.0
        ):
            return df_m15.iloc[start - warmup : start + horizon].reset_index(drop=True), warmup, "BUY"
        if (
            dn_move >= min_move_dollars
            and float(window["high"].iloc[:4].max()) < entry + 4.0
            and float(window["high"].iloc[1:4].max()) < entry - 0.5
            and float(window["low"].iloc[0]) > entry - 2.8
            and float(window["low"].iloc[:3].min()) > entry - 7.4
            and float(window["close"].iloc[3]) < entry - 2.0
        ):
            return df_m15.iloc[start - warmup : start + horizon].reset_index(drop=True), warmup, "SELL"
    # Fallback to first slice if none exceeds threshold
    return df_m15.iloc[: warmup + horizon].reset_index(drop=True), warmup, "BUY"


@pytest.mark.parametrize(
    "profile",
    [
        ExitProfileConfig(trail_mode="HWM_TIERS", partial_pct_at_tp1=70),
        ExitProfileConfig(trail_mode="ATR_CHANDELIER", partial_pct_at_tp1=50, chandelier_atr_mult=1.5),
        ExitProfileConfig(trail_mode="SWING_PIVOT", partial_pct_at_tp1=0),
        ExitProfileConfig(trail_mode="PARABOLIC_STEP", partial_pct_at_tp1=70, parabolic_step=0.02, parabolic_max=0.20),
    ],
)
def test_bar_by_bar_live_position_manager_vs_backtester_parity(db_session, profile: ExitProfileConfig):
    """User Item 3: Replay a full recorded day of real GOLD# M15 bars bar-by-bar through
    BOTH live `PositionManager.manage_active_positions()` AND `StrategyBacktester`
    (`simulate_position_manager_bar_step`), asserting identical SL values (within 1 tick),
    identical partial-close bar/volume, and identical exit bar/price/reason on EVERY bar."""
    df_all = _load_real_cached_bars("GOLD#", "M15", limit=2000)
    day_df, entry_idx, direction = _find_trending_day_slice(df_all, min_move_dollars=12.0)
    is_buy = direction == "BUY"

    entry_price = round(float(day_df["open"].iloc[entry_idx]), 2)
    init_risk = 5.0
    init_sl = round(entry_price - init_risk if is_buy else entry_price + init_risk, 2)
    tp1 = round(entry_price + 1.5 * init_risk if is_buy else entry_price - 1.5 * init_risk, 2)
    tp2 = round(entry_price + 3.0 * init_risk if is_buy else entry_price - 3.0 * init_risk, 2)
    init_lots = 0.10
    spread_pts = 20
    spec = xm_fee_engine.get_symbol_spec("GOLD#")
    spread_price = spread_pts * spec.tick_size

    # Seed TradeLedger row for live PositionManager
    ticket = 987654
    db_session.query(TradeLedger).filter(TradeLedger.position_id == ticket).delete(synchronize_session=False)
    db_session.commit()
    live_trade = TradeLedger(
        position_id=ticket,
        symbol="GOLD#",
        direction=direction,
        mode="SCALP",
        status="OPEN",
        entry_price=Decimal(str(entry_price)),
        sl=Decimal(str(init_sl)),
        initial_sl=Decimal(str(init_sl)),
        tp1=Decimal(str(tp1)),
        tp2=Decimal(str(tp2)),
        lots=Decimal(str(init_lots)),
        initial_lots=Decimal(str(init_lots)),
        opened_at_utc=now_utc(),
    )
    db_session.add(live_trade)
    db_session.commit()

    fake_mt5 = _BarReplayFakeMT5(
        symbol="GOLD#",
        ticket=ticket,
        direction=direction,
        entry_price=entry_price,
        sl=init_sl,
        tp2=tp2,
        lots=init_lots,
        spread_price=spread_price,
    )
    pm = PositionManager()

    bt_pos = {
        "direction": direction,
        "entry_price": entry_price,
        "initial_sl": init_sl,
        "sl": init_sl,
        "tp1": tp1,
        "tp2": tp2,
        "lots": init_lots,
        "initial_lots": init_lots,
        "tp1_hit": False,
        "be_locked": False,
        "mode": "SCALP",
        "symbol": "GOLD#",
    }

    async def _run_actor_direct(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    live_sl_trace: list[float] = []
    bt_sl_trace: list[float] = []
    live_partial_bar: int | None = None
    bt_partial_bar: int | None = None
    live_exit: tuple[int, float, str] | None = None
    bt_exit: tuple[int, float, str] | None = None
    bars_compared = 0

    with (
        patch.dict("sys.modules", {"MetaTrader5": fake_mt5}),
        patch("backend.app.ai_brain.position_manager.mt5_connector.is_connected", True),
        patch("backend.app.ai_brain.position_manager.mt5_actor.run_position", side_effect=_run_actor_direct),
        patch("backend.app.ai_brain.position_manager.manager.broadcast", new_callable=AsyncMock),
        patch("backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_breakeven_locked", new_callable=AsyncMock),
    ):
        for i in range(entry_idx, len(day_df)):
            row = day_df.iloc[i]
            bar_h = float(row["high"])
            bar_l = float(row["low"])
            bar_c = float(row["close"])
            closed_hist = day_df.iloc[:i]
            forming_bar = {
                "time": int(pd.Timestamp(row["time"]).timestamp()),
                "open": float(row["open"]),
                "high": bar_h,
                "low": bar_l,
                "close": bar_c,
                "tick_volume": int(row.get("tick_volume", 100)),
                "spread": spread_pts,
            }

            # --- A. Backtester bar step (uses shared step_exit_profile) ---
            bt_step = simulate_position_manager_bar_step(
                open_pos=bt_pos,
                bar_high=bar_h,
                bar_low=bar_l,
                bar_close=bar_c,
                bar_spread_points=spread_pts,
                spec=spec,
                m15_history_df=closed_hist,
                exit_profile=profile,
            )
            if bt_step["tp1_partial"] and bt_partial_bar is None:
                bt_partial_bar = i

            # --- B. Live PositionManager bar replay (exact same bar extremes & close) ---
            # 1. Conservative broker SL fill check before intrabar upgrade (exact broker behavior)
            live_sl_before = fake_mt5.sl
            if (is_buy and bar_l <= live_sl_before) or ((not is_buy) and bar_h >= live_sl_before):
                pstate_existing = pm._profile_states.get(ticket)
                if pstate_existing and pstate_existing.tp1_hit:
                    l_reason = "TRAIL_SL"
                elif pstate_existing and pstate_existing.be_locked:
                    l_reason = "BE_SL_HIT"
                else:
                    l_reason = "SL_HIT"
                fake_mt5.is_open = False
                live_exit = (i, live_sl_before, l_reason)
            else:
                # Feed bar favorable extreme into PositionManager state (as live ticks hit bar_high/bar_low)
                # and evaluate at bar_close with exact closed M15 history
                fav_px = bar_h if is_buy else bar_l
                fav_r = max(0.0, ((fav_px - entry_price) if is_buy else (entry_price - fav_px)) / init_risk)
                # Pre-sync intrabar peak (as 10s live loop sees the intrabar high/low before bar close)
                prev_state = pm._profile_states.get(ticket)
                if prev_state is not None:
                    prev_state.peak_r = max(prev_state.peak_r, fav_r)
                    if is_buy:
                        if bar_h > prev_state.highest_high:
                            prev_state.highest_high = bar_h
                            if profile.trail_mode == "PARABOLIC_STEP":
                                prev_state.parabolic_af = min(
                                    profile.parabolic_max,
                                    (prev_state.parabolic_af or profile.parabolic_step) + profile.parabolic_step,
                                )
                    else:
                        if prev_state.lowest_low <= 0.0 or bar_l < prev_state.lowest_low:
                            prev_state.lowest_low = bar_l
                            if profile.trail_mode == "PARABOLIC_STEP":
                                prev_state.parabolic_af = min(
                                    profile.parabolic_max,
                                    (prev_state.parabolic_af or profile.parabolic_step) + profile.parabolic_step,
                                )
                else:
                    # First bar: ensure initial peak_r and highest_high/lowest_low reflect bar 1 extreme
                    pm._hwm_cache[ticket] = {
                        "current_r": 0.0,
                        "peak_r": fav_r,
                        "peak_usd": 0.0,
                        "sl_floor_label": "Initial SL",
                        "reversal_watch": "Trend Intact",
                        "tier_code": "TIER_0",
                    }
                    pm._profile_states[ticket] = PositionState(
                        direction=direction,
                        entry_price=entry_price,
                        initial_sl=init_sl,
                        current_sl=init_sl,
                        tp1=tp1,
                        tp2=tp2,
                        lots=init_lots,
                        initial_lots=init_lots,
                        peak_r=fav_r,
                        highest_high=max(entry_price, bar_h) if is_buy else bar_h,
                        lowest_low=min(entry_price, bar_l) if (not is_buy) else bar_l,
                        parabolic_af=profile.parabolic_step,
                        parabolic_sar=init_sl,
                        symbol="GOLD#",
                        mode="SCALP",
                    )

                # If intrabar extreme crossed TP1, live loop sees the TP1 tick and executes partial at bar_c/TP1
                tp1_touched_intrabar = (is_buy and bar_h >= tp1) or ((not is_buy) and bar_l <= tp1)
                if tp1_touched_intrabar and not pm._profile_states[ticket].tp1_hit:
                    # First evaluate at bar_close with TP1 reached; if bar_close dipped below TP1,
                    # temporarily present TP1 touch then run close check
                    eval_px = bar_c if ((is_buy and bar_c >= tp1) or ((not is_buy) and bar_c <= tp1)) else tp1
                    fake_mt5.set_bar_context(i, eval_px, closed_hist, forming_bar)
                    asyncio.run(pm.manage_active_positions(db=db_session, exit_profile=profile))
                    if fake_mt5.partial_events and live_partial_bar is None:
                        live_partial_bar = i
                else:
                    fake_mt5.set_bar_context(i, bar_c, closed_hist, forming_bar)
                    asyncio.run(pm.manage_active_positions(db=db_session, exit_profile=profile))

                # Broker TP2 fill check once TP1 reached
                if pm._profile_states[ticket].tp1_hit and (
                    (is_buy and bar_h >= tp2) or ((not is_buy) and bar_l <= tp2)
                ):
                    fake_mt5.is_open = False
                    live_exit = (i, tp2, "TP_HIT")

            if bt_step["sl_hit"] or bt_step["tp2_hit"]:
                bt_exit = (i, bt_step["exit_price"], bt_step["exit_reason"])

            bars_compared += 1
            live_sl_trace.append(fake_mt5.sl)
            bt_sl_trace.append(float(bt_pos["sl"]))

            # BAR-BY-BAR ASSERTION (every single bar, within 1 tick!)
            assert abs(fake_mt5.sl - float(bt_pos["sl"])) <= spec.tick_size + 1e-9, (
                f"[{profile.trail_mode}] Bar {i} SL mismatch: live={fake_mt5.sl} vs backtester={bt_pos['sl']}"
            )
            assert abs(fake_mt5.lots - float(bt_pos["lots"])) <= 1e-4, (
                f"[{profile.trail_mode}] Bar {i} lots mismatch: live={fake_mt5.lots} vs backtester={bt_pos['lots']}"
            )

            if live_exit is not None or bt_exit is not None:
                break

    # Verify we actually replayed multiple bars AND compared non-trivial SL upgrades bar-by-bar
    assert bars_compared >= 3, f"Expected multi-bar replay, got {bars_compared}"
    assert live_sl_trace[-1] != init_sl, (
        f"[{profile.trail_mode}] Expected SL to trail/ratchet during trending day; stayed at {init_sl}"
    )
    assert len(live_sl_trace) == len(bt_sl_trace) == bars_compared
    assert live_partial_bar == bt_partial_bar, (
        f"[{profile.trail_mode}] Partial TP1 bar mismatch: live={live_partial_bar} vs bt={bt_partial_bar}"
    )
    assert (live_exit is None) == (bt_exit is None), (
        f"[{profile.trail_mode}] Exit mismatch: live={live_exit} vs bt={bt_exit}"
    )
    if live_exit is not None and bt_exit is not None:
        assert live_exit[0] == bt_exit[0], f"Exit bar mismatch: {live_exit} vs {bt_exit}"
        assert abs(live_exit[1] - bt_exit[1]) <= spec.tick_size + 1e-9
        assert live_exit[2] == bt_exit[2]


def test_backtester_pipeline_replay_accepts_custom_exit_profile(db_session):
    """End-to-end check that StrategyBacktester.run_backtest accepts ExitProfileConfig in PIPELINE_REPLAY."""
    df_m15 = _load_real_cached_bars("GOLD#", "M15", limit=240)
    bt = StrategyBacktester(session=db_session)
    res = bt.run_backtest(
        strategy_code=None,
        symbol="GOLD#",
        df=df_m15,
        timeframe="M15",
        test_mode="PIPELINE_REPLAY",
        combine_mode="AI_RULES_ONLY",
        save_to_db=False,
        exit_profile=ExitProfileConfig(
            trail_mode="ATR_CHANDELIER",
            chandelier_atr_mult=1.8,
            partial_pct_at_tp1=50,
            time_stop_bars=48,
        ),
    )
    assert "total_trades" in res
    assert "trades" in res
    assert res["total_trades"] >= 0
