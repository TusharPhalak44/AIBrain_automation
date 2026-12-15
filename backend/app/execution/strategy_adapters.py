"""Strategy Protocol Adapters for Built-In Strategies & Gemini PRE_TRIGGER Plans (V5 Phase 3).

Wraps:
  1. `liquidity_sweep_fvg_v1`       — Liquidity Sweep + FVG Reversal (SCALP)
  2. `session_breakout_v1`          — London & NY Session Breakout (SCALP)
  3. `ema_pullback_v1`              — H1/H4 EMA Trend Pullback + ATR (SWING)
  4. `crypto_volatility_squeeze_v1` — 24/7 Crypto Volatility Squeeze (SCALP/SWING)
  5. `gemini_pre_trigger_v1`        — Armed Gemini PRE_TRIGGER TradePlan evaluated deterministically via M1/M5/M15 trigger

All implementations operate strictly on the closed bars passed in `bars` (zero look-ahead).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd

from backend.app.ai_brain.m1_trigger_watcher import evaluate_m1_trigger
from backend.app.execution.strategy_protocol import Signal, Strategy, validate_strategy_params
from backend.app.strategy_lab.indicators import (
    atr,
    detect_fvg,
    detect_liquidity_sweep,
    ema,
    rsi,
)


def _pick_bars(bars: Dict[str, pd.DataFrame], preferred_tfs: tuple[str, ...]) -> Optional[pd.DataFrame]:
    if not bars:
        return None
    for tf in preferred_tfs:
        df = bars.get(tf)
        if df is not None and len(df) > 0:
            return df
    for df in bars.values():
        if df is not None and len(df) > 0:
            return df
    return None


class LiquiditySweepFVGStrategy:
    """Built-in #1: Liquidity Sweep + Fair Value Gap (FVG) Reversal."""

    id: str = "liquidity_sweep_fvg_v1"
    params_schema: Dict[str, Dict[str, Any]] = {
        "sweep_lookback": {"type": "int", "min": 8, "max": 60, "step": 4, "default": 20},
        "atr_period": {"type": "int", "min": 7, "max": 28, "step": 7, "default": 14},
        "atr_sl_mult": {"type": "float", "min": 1.2, "max": 3.0, "step": 0.2, "default": 1.2},
        "require_fvg": {"type": "bool", "default": False},
        "entry_type": {"type": "choice", "choices": ["MARKET", "LIMIT"], "default": "MARKET"},
    }

    def signal(
        self,
        features: Dict[str, Any],
        bars: Dict[str, pd.DataFrame],
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Signal]:
        p = validate_strategy_params(self.params_schema, params)
        df_raw = _pick_bars(bars, ("M15", "M5", "H1"))
        min_need = max(p["sweep_lookback"], p["atr_period"]) + 5
        if df_raw is None or len(df_raw) < min_need:
            return None
        df = df_raw.iloc[-(min_need + 10) :] if len(df_raw) > (min_need + 10) else df_raw

        sweeps = detect_liquidity_sweep(df, lookback=p["sweep_lookback"])
        fvg = detect_fvg(df)
        atr_vals = atr(df, period=p["atr_period"])
        cur_atr = float(atr_vals.iloc[-1])
        if cur_atr <= 0 or pd.isna(cur_atr):
            return None

        cur_close = float(df["close"].iloc[-1])
        cur_open = float(df["open"].iloc[-1])
        cur_low = float(df["low"].iloc[-1])
        cur_high = float(df["high"].iloc[-1])

        recent_sweep = int(sweeps.iloc[-1])
        if recent_sweep == 0 and len(sweeps) >= 2:
            recent_sweep = int(sweeps.iloc[-2])

        has_bull_fvg = bool(fvg["fvg_bullish"].iloc[-1] or (len(fvg) >= 2 and fvg["fvg_bullish"].iloc[-2]))
        has_bear_fvg = bool(fvg["fvg_bearish"].iloc[-1] or (len(fvg) >= 2 and fvg["fvg_bearish"].iloc[-2]))
        sl_buf = cur_atr * p["atr_sl_mult"]

        if recent_sweep == 1 and (has_bull_fvg or (not p["require_fvg"] and cur_close > cur_open)):
            inv = round(cur_low - sl_buf, 6)
            if cur_close > inv:
                return Signal(
                    direction="BUY",
                    entry_type=p["entry_type"],
                    entry_price=cur_close,
                    invalidation_price=inv,
                    reason="Sell-side liquidity sweep confirmed with bullish displacement/FVG.",
                    archetype="LIQUIDITY_SWEEP_REVERSAL",
                    mode="SCALP",
                    strategy_id=self.id,
                    metadata={"has_fvg": has_bull_fvg, "atr": cur_atr},
                )
        elif recent_sweep == -1 and (has_bear_fvg or (not p["require_fvg"] and cur_close < cur_open)):
            inv = round(cur_high + sl_buf, 6)
            if inv > cur_close:
                return Signal(
                    direction="SELL",
                    entry_type=p["entry_type"],
                    entry_price=cur_close,
                    invalidation_price=inv,
                    reason="Buy-side liquidity sweep confirmed with bearish displacement/FVG.",
                    archetype="LIQUIDITY_SWEEP_REVERSAL",
                    mode="SCALP",
                    strategy_id=self.id,
                    metadata={"has_fvg": has_bear_fvg, "atr": cur_atr},
                )
        return None


class SessionBreakoutStrategy:
    """Built-in #2: London & NY Session Range Breakout."""

    id: str = "session_breakout_v1"
    params_schema: Dict[str, Dict[str, Any]] = {
        "session_range_bars": {"type": "int", "min": 6, "max": 36, "step": 2, "default": 12},
        "atr_period": {"type": "int", "min": 7, "max": 28, "step": 7, "default": 14},
        "atr_sl_mult": {"type": "float", "min": 1.2, "max": 3.0, "step": 0.2, "default": 1.5},
        "entry_type": {"type": "choice", "choices": ["MARKET", "STOP"], "default": "MARKET"},
    }

    def signal(
        self,
        features: Dict[str, Any],
        bars: Dict[str, pd.DataFrame],
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Signal]:
        p = validate_strategy_params(self.params_schema, params)
        df_raw = _pick_bars(bars, ("M15", "M30", "H1"))
        lookback = p["session_range_bars"]
        min_need = max(lookback, p["atr_period"]) + 5
        if df_raw is None or len(df_raw) < min_need:
            return None
        df = df_raw.iloc[-(min_need + 10) :] if len(df_raw) > (min_need + 10) else df_raw

        range_slice = df.iloc[-lookback - 1 : -1]
        range_high = float(range_slice["high"].max())
        range_low = float(range_slice["low"].min())
        range_mid = (range_high + range_low) / 2.0

        cur_close = float(df["close"].iloc[-1])
        cur_open = float(df["open"].iloc[-1])
        prev_close = float(df["close"].iloc[-2])

        cur_atr = float(atr(df, period=p["atr_period"]).iloc[-1])
        if cur_atr <= 0 or pd.isna(cur_atr):
            return None

        if cur_close > range_high and prev_close <= range_high and cur_close > cur_open:
            inv = round(min(range_mid, cur_close - cur_atr * p["atr_sl_mult"]), 6)
            if cur_close > inv:
                return Signal(
                    direction="BUY",
                    entry_type=p["entry_type"],
                    entry_price=cur_close,
                    invalidation_price=inv,
                    reason=f"Bullish session breakout above {range_high:.5f}.",
                    archetype="SESSION_BREAKOUT",
                    mode="SCALP",
                    strategy_id=self.id,
                    metadata={"range_high": range_high, "range_low": range_low, "atr": cur_atr},
                )
        elif cur_close < range_low and prev_close >= range_low and cur_close < cur_open:
            inv = round(max(range_mid, cur_close + cur_atr * p["atr_sl_mult"]), 6)
            if inv > cur_close:
                return Signal(
                    direction="SELL",
                    entry_type=p["entry_type"],
                    entry_price=cur_close,
                    invalidation_price=inv,
                    reason=f"Bearish session breakout below {range_low:.5f}.",
                    archetype="SESSION_BREAKOUT",
                    mode="SCALP",
                    strategy_id=self.id,
                    metadata={"range_high": range_high, "range_low": range_low, "atr": cur_atr},
                )
        return None


class EMAPullbackStrategy:
    """Built-in #3: H1/H4 EMA Trend Pullback + ATR."""

    id: str = "ema_pullback_v1"
    params_schema: Dict[str, Dict[str, Any]] = {
        "fast_ema": {"type": "int", "min": 10, "max": 34, "step": 3, "default": 21},
        "slow_ema": {"type": "int", "min": 35, "max": 100, "step": 5, "default": 50},
        "atr_period": {"type": "int", "min": 7, "max": 28, "step": 7, "default": 14},
        "atr_sl_mult": {"type": "float", "min": 1.2, "max": 3.5, "step": 0.25, "default": 1.8},
        "rsi_buy_floor": {"type": "float", "min": 35.0, "max": 55.0, "step": 2.5, "default": 45.0},
        "rsi_sell_ceil": {"type": "float", "min": 45.0, "max": 65.0, "step": 2.5, "default": 55.0},
        "entry_type": {"type": "choice", "choices": ["MARKET", "LIMIT"], "default": "MARKET"},
    }

    def signal(
        self,
        features: Dict[str, Any],
        bars: Dict[str, pd.DataFrame],
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Signal]:
        p = validate_strategy_params(self.params_schema, params)
        df = _pick_bars(bars, ("H1", "H4", "M15"))
        if df is None or len(df) < p["slow_ema"] + 10:
            return None

        closes = df["close"].astype(float)
        e_fast = ema(closes, period=p["fast_ema"])
        e_slow = ema(closes, period=p["slow_ema"])
        atr_vals = atr(df, period=p["atr_period"])
        rsi_vals = rsi(closes, period=14)

        cur_close = float(closes.iloc[-1])
        cur_open = float(df["open"].iloc[-1])
        cur_low = float(df["low"].iloc[-1])
        cur_high = float(df["high"].iloc[-1])
        f_now = float(e_fast.iloc[-1])
        s_now = float(e_slow.iloc[-1])
        cur_atr = float(atr_vals.iloc[-1])
        cur_rsi = float(rsi_vals.iloc[-1])
        if cur_atr <= 0 or pd.isna(cur_atr):
            return None

        if f_now > s_now and cur_low <= f_now * 1.001 and cur_close > f_now and cur_close > cur_open and cur_rsi >= p["rsi_buy_floor"]:
            inv = round(min(cur_low, s_now) - (cur_atr * p["atr_sl_mult"]), 6)
            if cur_close > inv:
                return Signal(
                    direction="BUY",
                    entry_type=p["entry_type"],
                    entry_price=cur_close,
                    invalidation_price=inv,
                    reason=f"Bullish EMA({p['fast_ema']}/{p['slow_ema']}) pullback bounce.",
                    archetype="EMA_TREND_PULLBACK",
                    mode="SWING",
                    strategy_id=self.id,
                    metadata={"ema_fast": f_now, "ema_slow": s_now, "rsi": cur_rsi, "atr": cur_atr},
                )
        elif f_now < s_now and cur_high >= f_now * 0.999 and cur_close < f_now and cur_close < cur_open and cur_rsi <= p["rsi_sell_ceil"]:
            inv = round(max(cur_high, s_now) + (cur_atr * p["atr_sl_mult"]), 6)
            if inv > cur_close:
                return Signal(
                    direction="SELL",
                    entry_type=p["entry_type"],
                    entry_price=cur_close,
                    invalidation_price=inv,
                    reason=f"Bearish EMA({p['fast_ema']}/{p['slow_ema']}) pullback rejection.",
                    archetype="EMA_TREND_PULLBACK",
                    mode="SWING",
                    strategy_id=self.id,
                    metadata={"ema_fast": f_now, "ema_slow": s_now, "rsi": cur_rsi, "atr": cur_atr},
                )
        return None


class CryptoVolatilitySqueezeStrategy:
    """Built-in #4: 24/7 Crypto Bollinger Volatility Squeeze Expansion."""

    id: str = "crypto_volatility_squeeze_v1"
    params_schema: Dict[str, Dict[str, Any]] = {
        "bb_period": {"type": "int", "min": 10, "max": 40, "step": 5, "default": 20},
        "bb_std": {"type": "float", "min": 1.5, "max": 3.0, "step": 0.25, "default": 2.0},
        "squeeze_lookback": {"type": "int", "min": 10, "max": 60, "step": 5, "default": 30},
        "atr_period": {"type": "int", "min": 7, "max": 28, "step": 7, "default": 14},
        "atr_sl_mult": {"type": "float", "min": 1.2, "max": 3.0, "step": 0.25, "default": 1.5},
        "entry_type": {"type": "choice", "choices": ["MARKET", "STOP"], "default": "MARKET"},
    }

    def signal(
        self,
        features: Dict[str, Any],
        bars: Dict[str, pd.DataFrame],
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Signal]:
        p = validate_strategy_params(self.params_schema, params)
        df = _pick_bars(bars, ("M15", "H1", "M5"))
        min_bars = max(p["bb_period"], p["squeeze_lookback"]) + 10
        if df is None or len(df) < min_bars:
            return None

        closes = df["close"].astype(float)
        bb_mid = closes.rolling(window=p["bb_period"]).mean()
        bb_std_s = closes.rolling(window=p["bb_period"]).std()
        bb_upper = bb_mid + (p["bb_std"] * bb_std_s)
        bb_lower = bb_mid - (p["bb_std"] * bb_std_s)
        atr_vals = atr(df, period=p["atr_period"])
        cur_atr = float(atr_vals.iloc[-1])
        if cur_atr <= 0 or pd.isna(cur_atr):
            return None

        bw = (bb_upper - bb_lower) / bb_mid.replace(0.0, np.nan)
        prev_bw = bw.iloc[-p["squeeze_lookback"] - 1 : -1].dropna()
        if prev_bw.empty:
            return None
        recent_min_bw = float(bw.iloc[-5:-1].min())
        squeeze_thresh = float(prev_bw.quantile(0.25))
        was_squeezed = recent_min_bw <= squeeze_thresh

        cur_close = float(closes.iloc[-1])
        cur_upper = float(bb_upper.iloc[-1])
        cur_lower = float(bb_lower.iloc[-1])
        cur_mid = float(bb_mid.iloc[-1])

        if was_squeezed and cur_close > cur_upper:
            inv = round(min(cur_mid, cur_close - cur_atr * p["atr_sl_mult"]), 6)
            if cur_close > inv:
                return Signal(
                    direction="BUY",
                    entry_type=p["entry_type"],
                    entry_price=cur_close,
                    invalidation_price=inv,
                    reason="Volatility squeeze bullish expansion above upper Bollinger Band.",
                    archetype="VOLATILITY_SQUEEZE",
                    mode="SCALP",
                    strategy_id=self.id,
                    metadata={"bb_upper": cur_upper, "bb_mid": cur_mid, "atr": cur_atr},
                )
        elif was_squeezed and cur_close < cur_lower:
            inv = round(max(cur_mid, cur_close + cur_atr * p["atr_sl_mult"]), 6)
            if inv > cur_close:
                return Signal(
                    direction="SELL",
                    entry_type=p["entry_type"],
                    entry_price=cur_close,
                    invalidation_price=inv,
                    reason="Volatility squeeze bearish expansion below lower Bollinger Band.",
                    archetype="VOLATILITY_SQUEEZE",
                    mode="SCALP",
                    strategy_id=self.id,
                    metadata={"bb_lower": cur_lower, "bb_mid": cur_mid, "atr": cur_atr},
                )
        return None


class GeminiPreTriggerStrategy:
    """Adapter wrapping an armed Gemini PRE_TRIGGER TradePlan as a deterministic Strategy.

    Gemini ONLY supplies the zone, direction, invalidation level, and required trigger type;
    this Strategy deterministically evaluates closed M1/M5 bars using `m1_trigger_watcher`
    with zero LLM calls in the trigger path.
    """

    id: str = "gemini_pre_trigger_v1"
    params_schema: Dict[str, Dict[str, Any]] = {
        "trigger_tf": {"type": "choice", "choices": ["M1", "M5", "M15"], "default": "M1"},
        "max_spread_points": {"type": "int", "min": 5, "max": 500, "step": 5, "default": 45},
    }

    def signal(
        self,
        features: Dict[str, Any],
        bars: Dict[str, pd.DataFrame],
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Signal]:
        p = validate_strategy_params(self.params_schema, params)
        plan = (params or {}).get("plan") or features.get("armed_plan")
        if not plan:
            return None

        trig_tf = str(p["trigger_tf"]).upper()
        df_trig = bars.get(trig_tf)
        if df_trig is None or df_trig.empty:
            df_trig = _pick_bars(bars, ("M1", "M5", "M15"))
        if df_trig is None or len(df_trig) < 5:
            return None

        from types import SimpleNamespace

        if isinstance(plan, dict):
            direction = str(plan.get("direction", "BUY")).upper()
            z_low = float(plan.get("zone_low", plan.get("entry_zone_low", 0.0)))
            z_high = float(plan.get("zone_high", plan.get("entry_zone_high", 0.0)))
            invalidation = float(plan.get("invalidation_price", 0.0))
            req_trigger = str(
                plan.get("required_trigger_type", plan.get("required_m1_trigger", "M1_SWEEP_DISPLACEMENT"))
            )
            mode = str(plan.get("mode", "SCALP")).upper()
            archetype = str(plan.get("setup_archetype", "PRE_TRIGGER_EXECUTION"))
            confidence = float(plan.get("confidence", 0.75) or 0.75)
            plan_id = plan.get("id")
            plan_obj = SimpleNamespace(
                direction=direction,
                zone_low=z_low,
                zone_high=z_high,
                invalidation_price=invalidation,
                required_trigger_type=req_trigger,
                setup_archetype=archetype,
                expires_at_utc=plan.get("expires_at_utc"),
            )
        else:
            direction = str(getattr(plan, "direction", "BUY")).upper()
            invalidation = float(getattr(plan, "invalidation_price", 0.0) or 0.0)
            mode = str(getattr(plan, "mode", "SCALP") or "SCALP").upper()
            archetype = str(getattr(plan, "setup_archetype", "PRE_TRIGGER_EXECUTION") or "PRE_TRIGGER_EXECUTION")
            confidence = float(getattr(plan, "confidence", 0.75) or 0.75)
            plan_id = getattr(plan, "id", None)
            plan_obj = plan

        ev = evaluate_m1_trigger(
            plan=plan_obj,
            df_m1=df_trig,
            current_spread_points=int(round(float(features.get("spread_points", 0.0) or 0.0))),
            max_spread_points=int(p["max_spread_points"]),
            news_blackout_active=bool(features.get("news_blackout_active", False)),
            current_htf_bias=features.get("htf_bias_consensus"),
            exclude_forming=False,  # bars are already strictly closed
        )
        if ev.get("action") != "TRIGGER":
            return None

        trig_price = float(ev.get("trigger_price") or df_trig["close"].iloc[-1])
        return Signal(
            direction=direction,
            entry_type="MARKET",
            entry_price=trig_price,
            invalidation_price=invalidation,
            reason=f"Gemini PRE_TRIGGER confirmed deterministically on {trig_tf}: {ev.get('reason', '')}",
            archetype=archetype,
            mode=mode,
            strategy_id=self.id,
            confidence=confidence,
            metadata={"trigger_event": ev, "plan_id": plan_id},
        )


STRATEGY_REGISTRY: Dict[str, Strategy] = {
    "liquidity_sweep_fvg_v1": LiquiditySweepFVGStrategy(),
    "session_breakout_v1": SessionBreakoutStrategy(),
    "ema_pullback_v1": EMAPullbackStrategy(),
    "crypto_volatility_squeeze_v1": CryptoVolatilitySqueezeStrategy(),
    "gemini_pre_trigger_v1": GeminiPreTriggerStrategy(),
}


def register_dynamic_strategy(strategy: Strategy) -> None:
    """Register a validated AI-invented DSLStrategyAdapter so factory & Shadow/Demo can resolve it."""
    STRATEGY_REGISTRY[strategy.id] = strategy


def get_strategy(strategy_id: str) -> Strategy:
    if strategy_id not in STRATEGY_REGISTRY:
        raise KeyError(f"Unknown strategy_id '{strategy_id}'. Available: {sorted(STRATEGY_REGISTRY.keys())}")
    return STRATEGY_REGISTRY[strategy_id]


def list_strategies() -> List[Dict[str, Any]]:
    return [
        {"id": s.id, "params_schema": s.params_schema}
        for s in STRATEGY_REGISTRY.values()
    ]
