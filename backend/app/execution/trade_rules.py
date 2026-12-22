"""Parameterised Entry, Stop-Loss, Target, and Position Sizing Rules (AIBrain V5 Module B / Phase 3).

Plan Sections 4.2, 4.3, 4.4, 4.6:
  - Entry rules: MARKET at bar close, LIMIT at retracement (Fib 38/50/62 or FVG midpoint),
    or STOP on breakout; trigger_tf (M1/M5/M15); max_entry_drift_atr (0.15); limit_ttl_bars.
  - Stop-loss rules: M15_STRUCTURE, ATR_MULT, SWING_POINT, FIXED_R_FROM_INVALIDATION;
    sl_buffer_atr; hard floor SL >= 1.2 * M15 ATR and spread <= per-pair/per-mode cap (core.friction_caps) of SL.
  - Target rules: FIXED_R, STRUCTURE, ATR_MULT; partial_pct_at_tp1 (0/50/70); tp2_mode;
    blended R:R floor via `risk_engine.validate_trade_geometry_and_rr`.
  - Position sizing: `risk_engine.calculate_lot_size(equity, base_risk_pct * clamp(mult, 0, 1), ...)`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd

from backend.app.ai_brain.swing_structure_engine import compute_short_horizon_targets
from backend.app.core.instruments import get_point_size, get_symbol_spec
from backend.app.core.risk_engine import get_min_tp1_rr, risk_engine
from backend.app.core.risk_governor import clamp_adaptive_risk_multiplier
from backend.app.execution.strategy_protocol import Signal
from backend.app.strategy_lab.indicators import atr, detect_fvg, swing_highs, swing_lows


@dataclass
class EntryRuleConfig:
    entry_type: str = "MARKET"  # MARKET | LIMIT | STOP
    limit_anchor: str = "FIB_50"  # FIB_38 | FIB_50 | FIB_62 | FVG_MIDPOINT | SIGNAL_PRICE
    trigger_tf: str = "M15"  # M1 | M5 | M15
    max_entry_drift_atr: float = 0.15
    limit_ttl_bars: int = 12

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SLRuleConfig:
    sl_mode: str = "M15_STRUCTURE"  # M15_STRUCTURE | ATR_MULT | SWING_POINT | FIXED_R_FROM_INVALIDATION
    atr_tf: str = "M15"
    atr_mult: float = 1.5
    sl_buffer_atr: float = 0.20
    swing_lookback: int = 20

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TPRuleConfig:
    tp_mode: str = "STRUCTURE"  # FIXED_R | STRUCTURE | ATR_MULT | STRATEGY | SWING_TARGET | SWING_LADDER
    tp1_r: float = 1.5
    tp2_r: float = 2.5
    tp1_atr_mult: float = 2.5
    tp2_atr_mult: float = 4.5
    partial_pct_at_tp1: int = 70  # 0 | 50 | 70
    tp2_mode: str = "SAME_AS_TP1"  # SAME_AS_TP1 | FIXED_R | STRUCTURE | ATR_MULT
    # SWING_TARGET mode: TP1 = most recent opposing confirmed swing beyond entry within the last
    # `swing_target_lookback` closed bars of `swing_tf` (fallback: tp1_r). TP2 = tp2_r (never < TP1).
    swing_target_lookback: int = 20
    swing_tf: str = ""
    # SWING_LADDER mode: scale out at up to `ladder_max_targets` successive swing levels beyond entry,
    # found in the last `ladder_lookback` closed bars and at least `ladder_min_gap_r` apart.
    ladder_max_targets: int = 4
    ladder_lookback: int = 150
    ladder_min_gap_r: float = 0.7

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _first_non_empty_df(bars_by_tf: Dict[str, pd.DataFrame], *tfs: str) -> Optional[pd.DataFrame]:
    """Safely return the first non-empty DataFrame matching `tfs` (or any entry) without boolean-testing a DataFrame."""
    if not bars_by_tf:
        return None
    for tf in tfs:
        df = bars_by_tf.get(tf)
        if df is not None and len(df) > 0:
            return df
    for df in bars_by_tf.values():
        if df is not None and len(df) > 0:
            return df
    return None


def compute_entry_plan(
    signal: Signal,
    bars_by_tf: Dict[str, pd.DataFrame],
    features: Dict[str, Any],
    cfg: Optional[EntryRuleConfig] = None,
    *,
    live_quote_price: Optional[float] = None,
    digits: int = 2,
) -> Dict[str, Any]:
    """Compute entry price & effective order type honoring anti-chase drift guard."""
    c = cfg or EntryRuleConfig(entry_type=signal.entry_type)
    is_buy = signal.direction.upper() == "BUY"
    e_type = (c.entry_type or signal.entry_type or "MARKET").upper()
    df_trig = _first_non_empty_df(bars_by_tf, c.trigger_tf.upper(), "M15")

    entry_price = float(signal.entry_price)
    if df_trig is not None and len(df_trig) >= 3:
        last_bar = df_trig.iloc[-1]
        bar_high = float(last_bar["high"])
        bar_low = float(last_bar["low"])
        bar_close = float(last_bar["close"])
        bar_rng = max(0.0, bar_high - bar_low)

        if e_type == "MARKET":
            entry_price = bar_close if entry_price <= 0 else entry_price
        elif e_type == "LIMIT":
            anchor = (c.limit_anchor or "FIB_50").upper()
            if anchor == "FVG_MIDPOINT":
                fvg = detect_fvg(df_trig)
                fvg_mid = None
                for k in range(1, min(4, len(df_trig))):
                    if is_buy and bool(fvg["fvg_bullish"].iloc[-k]):
                        top = float(df_trig["low"].iloc[-k])
                        bot = float(df_trig["high"].iloc[-k - 2]) if (len(df_trig) >= k + 2) else bar_low
                        fvg_mid = (top + bot) / 2.0
                        break
                    if (not is_buy) and bool(fvg["fvg_bearish"].iloc[-k]):
                        bot = float(df_trig["high"].iloc[-k])
                        top = float(df_trig["low"].iloc[-k - 2]) if (len(df_trig) >= k + 2) else bar_high
                        fvg_mid = (top + bot) / 2.0
                        break
                entry_price = fvg_mid if fvg_mid is not None else (bar_high - 0.5 * bar_rng if is_buy else bar_low + 0.5 * bar_rng)
            elif anchor in ("FIB_38", "FIB_50", "FIB_62"):
                ratio = {"FIB_38": 0.382, "FIB_50": 0.50, "FIB_62": 0.618}[anchor]
                entry_price = (bar_high - ratio * bar_rng) if is_buy else (bar_low + ratio * bar_rng)
            else:
                entry_price = float(signal.entry_price)
        elif e_type == "STOP":
            # Breakout stop above last closed bar high (BUY) or below low (SELL)
            entry_price = bar_high if is_buy else bar_low

    # Anti-chase drift guard: convert MARKET -> LIMIT if live quote drifted > max_entry_drift_atr * ATR
    m15_atr = float(features.get("m15_atr_14") or 0.0)
    anti_chase_triggered = False
    if e_type == "MARKET" and live_quote_price is not None and m15_atr > 0:
        drift = abs(float(live_quote_price) - entry_price)
        if drift > float(c.max_entry_drift_atr) * m15_atr:
            e_type = "LIMIT"
            anti_chase_triggered = True

    return {
        "entry_type": e_type,
        "entry_price": round(float(entry_price), digits),
        "trigger_tf": c.trigger_tf.upper(),
        "limit_ttl_bars": int(c.limit_ttl_bars),
        "anti_chase_converted": anti_chase_triggered,
    }


def compute_stop_loss(
    signal: Signal,
    entry_price: float,
    bars_by_tf: Dict[str, pd.DataFrame],
    features: Dict[str, Any],
    cfg: Optional[SLRuleConfig] = None,
    *,
    symbol: str = "GOLD#",
    spread_price: float = 0.0,
    digits: int = 2,
) -> Dict[str, Any]:
    """Compute parameterised SL across M15_STRUCTURE, ATR_MULT, SWING_POINT, or FIXED_R_FROM_INVALIDATION.

    Always enforces the hard minimum floor SL >= 1.2 * M15 ATR.
    """
    c = cfg or SLRuleConfig()
    is_buy = signal.direction.upper() == "BUY"
    mode_u = (signal.mode or "SCALP").upper()
    sl_mode = (c.sl_mode or "M15_STRUCTURE").upper()

    m15_atr = float(features.get("m15_atr_14") or 0.0)
    tf_atr_map = features.get("atr_14_by_tf") or {}
    chosen_atr = float(tf_atr_map.get(c.atr_tf.upper()) or m15_atr)
    if chosen_atr <= 0:
        df_any = _first_non_empty_df(bars_by_tf, c.atr_tf.upper(), "M15")
        if df_any is not None and len(df_any) >= 2:
            chosen_atr = float(atr(df_any, 14).dropna().iloc[-1])
    if m15_atr <= 0:
        m15_atr = chosen_atr

    buffer_dist = float(c.sl_buffer_atr) * max(chosen_atr, 0.0)
    raw_sl = float(signal.invalidation_price)

    if sl_mode == "M15_STRUCTURE":
        df_m15 = bars_by_tf.get("M15")
        if df_m15 is not None and len(df_m15) >= 20:
            sh = compute_short_horizon_targets(
                symbol=symbol,
                direction=signal.direction,
                entry=entry_price,
                mode=mode_u,
                df_m15=df_m15,
                df_m5=bars_by_tf.get("M5"),
                df_m1=bars_by_tf.get("M1"),
                df_h1=bars_by_tf.get("H1"),
                df_h4=bars_by_tf.get("H4"),
                df_d1=bars_by_tf.get("D1"),
                exclude_forming=False,
                spread_price=spread_price,
                sl_mode="M15_STRUCTURE",
            )
            if sh.get("candidate_sl", 0.0) > 0:
                raw_sl = float(sh["candidate_sl"])
        elif chosen_atr > 0:
            raw_sl = (entry_price - max(1.2, c.atr_mult) * chosen_atr) if is_buy else (entry_price + max(1.2, c.atr_mult) * chosen_atr)
    elif sl_mode == "ATR_MULT":
        dist = max(1.2 * m15_atr, float(c.atr_mult) * chosen_atr)
        raw_sl = (entry_price - dist) if is_buy else (entry_price + dist)
    elif sl_mode == "SWING_POINT":
        df_sw = _first_non_empty_df(bars_by_tf, c.atr_tf.upper(), "M15")
        if df_sw is not None and len(df_sw) >= 10:
            if is_buy:
                piv = swing_lows(df_sw.tail(c.swing_lookback + 6), left=2, right=2).dropna()
                anchor = float(piv.iloc[-1]) if len(piv) > 0 else float(df_sw.tail(c.swing_lookback)["low"].min())
                raw_sl = anchor - buffer_dist
            else:
                piv = swing_highs(df_sw.tail(c.swing_lookback + 6), left=2, right=2).dropna()
                anchor = float(piv.iloc[-1]) if len(piv) > 0 else float(df_sw.tail(c.swing_lookback)["high"].max())
                raw_sl = anchor + buffer_dist
    elif sl_mode == "FIXED_R_FROM_INVALIDATION":
        inv = float(signal.invalidation_price)
        if inv > 0:
            raw_sl = (inv - buffer_dist) if is_buy else (inv + buffer_dist)

    # Hard geometry side check + 1.2x M15 ATR noise-stop floor
    min_sl_dist = 1.2 * m15_atr if m15_atr > 0 else 0.0
    if is_buy:
        if raw_sl >= entry_price or (min_sl_dist > 0 and (entry_price - raw_sl) < min_sl_dist):
            raw_sl = entry_price - max(min_sl_dist, abs(entry_price - signal.invalidation_price), 1e-4)
    else:
        if raw_sl <= entry_price or (min_sl_dist > 0 and (raw_sl - entry_price) < min_sl_dist):
            raw_sl = entry_price + max(min_sl_dist, abs(signal.invalidation_price - entry_price), 1e-4)

    final_sl = round(float(raw_sl), digits)
    sl_dist = abs(entry_price - final_sl)
    spread_pct = round((spread_price / sl_dist) * 100.0, 2) if sl_dist > 0 else 100.0
    from backend.app.core.friction_caps import get_max_spread_pct_of_sl

    max_spread_pct = get_max_spread_pct_of_sl(symbol, mode_u)

    return {
        "sl": final_sl,
        "sl_distance": round(sl_dist, digits + 2),
        "sl_mode": sl_mode,
        "spread_pct_of_sl": spread_pct,
        "spread_ok": spread_pct <= max_spread_pct,
        "m15_atr_14": m15_atr,
    }


def _recent_opposing_swing(df: Optional[pd.DataFrame], is_buy: bool, entry_price: float, lookback: int) -> Optional[float]:
    """Most recent confirmed swing high (BUY) / low (SELL) strictly beyond entry, within `lookback` bars.

    Causal: uses only the closed bars passed in; a pivot needs 2 closed bars on each side.
    """
    if df is None or len(df) < 6:
        return None
    window = df.tail(int(max(lookback, 5)) + 2)  # +2 so pivots inside the lookback can confirm
    piv = (swing_highs if is_buy else swing_lows)(window, left=2, right=2).dropna()
    for v in reversed(piv.tolist()):
        if (is_buy and v > entry_price) or ((not is_buy) and v < entry_price):
            return float(v)
    return None


def compute_swing_ladder(
    df: Optional[pd.DataFrame],
    is_buy: bool,
    entry_price: float,
    sl_dist: float,
    *,
    min_first_dist: float,
    fallback_first_r: float = 1.5,
    max_targets: int = 4,
    lookback: int = 150,
    min_gap_r: float = 0.7,
) -> List[float]:
    """Successive swing highs (BUY) / lows (SELL) beyond entry, nearest first.

    Causal: only confirmed pivots inside the closed bars passed in. Levels nearer than `min_first_dist`
    are skipped, since they cannot pay for the risk. When fewer swings exist than requested (for example
    at new highs) the ladder continues in steps of max(1R, min_gap_r).
    """
    if sl_dist <= 0:
        return []
    n = max(1, int(max_targets))
    gap = max(0.1, float(min_gap_r)) * sl_dist
    dists: List[float] = []
    if df is not None and len(df) >= 6:
        window = df.tail(int(max(lookback, 10)) + 2)
        piv = (swing_highs if is_buy else swing_lows)(window, left=2, right=2).dropna()
        for d in sorted((float(v) - entry_price) if is_buy else (entry_price - float(v)) for v in piv.tolist()):
            if d < min_first_dist or (dists and d - dists[-1] < gap):
                continue
            dists.append(d)
            if len(dists) >= n:
                break
    if not dists:
        dists.append(max(min_first_dist, float(fallback_first_r) * sl_dist))
    while len(dists) < n:
        dists.append(dists[-1] + max(sl_dist, gap))
    levels = [entry_price + d if is_buy else entry_price - d for d in dists]
    return [v for v in levels if v > 0]


def compute_targets(
    signal: Signal,
    entry_price: float,
    sl_price: float,
    bars_by_tf: Dict[str, pd.DataFrame],
    features: Dict[str, Any],
    cfg: Optional[TPRuleConfig] = None,
    *,
    symbol: str = "GOLD#",
    spread_price: float = 0.0,
    digits: int = 2,
) -> Dict[str, Any]:
    """Compute TP1 & TP2 across FIXED_R, STRUCTURE, and ATR_MULT modes and validate blended R:R floor."""
    c = cfg or TPRuleConfig()
    is_buy = signal.direction.upper() == "BUY"
    mode_u = (signal.mode or "SCALP").upper()
    tp_mode = (c.tp_mode or "STRUCTURE").upper()
    sl_dist = abs(entry_price - sl_price)
    if sl_dist <= 0:
        return {"valid": False, "reason": "Zero SL distance", "tp1": 0.0, "tp2": 0.0}

    m15_atr = float(features.get("m15_atr_14") or sl_dist)
    sign = 1.0 if is_buy else -1.0
    ladder: List[float] = []

    tp1 = entry_price + sign * (c.tp1_r * sl_dist)
    tp2 = entry_price + sign * (c.tp2_r * sl_dist)

    if tp_mode == "STRUCTURE":
        df_m15 = bars_by_tf.get("M15")
        if df_m15 is not None and len(df_m15) >= 20:
            sh = compute_short_horizon_targets(
                symbol=symbol,
                direction=signal.direction,
                entry=entry_price,
                mode=mode_u,
                df_m15=df_m15,
                df_h1=bars_by_tf.get("H1"),
                df_h4=bars_by_tf.get("H4"),
                df_d1=bars_by_tf.get("D1"),
                exclude_forming=False,
                spread_price=spread_price,
            )
            if sh.get("valid_target") and float(sh.get("candidate_tp1", 0.0)) > 0:
                tp1 = float(sh["candidate_tp1"])
                tp2 = float(sh.get("candidate_tp2") or tp1)
    elif tp_mode == "ATR_MULT":
        tp1 = entry_price + sign * (c.tp1_atr_mult * m15_atr)
        tp2 = entry_price + sign * (c.tp2_atr_mult * m15_atr)
    elif tp_mode == "STRATEGY":
        meta = getattr(signal, "metadata", None) or {}
        if float(meta.get("tp1") or 0.0) > 0.0:
            tp1 = float(meta["tp1"])
        if float(meta.get("tp2") or 0.0) > 0.0:
            tp2 = float(meta["tp2"])
    elif tp_mode == "FIXED_R":
        tp1 = entry_price + sign * (c.tp1_r * sl_dist)
        tp2 = entry_price + sign * (c.tp2_r * sl_dist)
    elif tp_mode == "SWING_TARGET":
        df_sw = _first_non_empty_df(bars_by_tf, *([c.swing_tf.upper()] if c.swing_tf else []), "M15")
        swing_tp = _recent_opposing_swing(df_sw, is_buy, entry_price, int(c.swing_target_lookback))
        if swing_tp is not None:
            tp1 = swing_tp
            fixed_tp2 = entry_price + sign * (c.tp2_r * sl_dist)
            tp2 = max(tp1, fixed_tp2) if is_buy else min(tp1, fixed_tp2)
        # else: keep the fixed-R tp1/tp2 computed above (fallback)
    elif tp_mode == "SWING_LADDER":
        df_sw = _first_non_empty_df(bars_by_tf, *([c.swing_tf.upper()] if c.swing_tf else []), "M15")
        ladder = compute_swing_ladder(
            df_sw,
            is_buy,
            entry_price,
            sl_dist,
            # Same net R:R floor the geometry gate enforces, plus one tick so rounding cannot fail it
            min_first_dist=get_min_tp1_rr(mode_u) * sl_dist + spread_price + 2.0 * 10.0 ** (-digits),
            fallback_first_r=float(c.tp1_r),
            max_targets=int(c.ladder_max_targets),
            lookback=int(c.ladder_lookback),
            min_gap_r=float(c.ladder_min_gap_r),
        )
        if ladder:
            tp1, tp2 = ladder[0], ladder[-1]

    # Optional independent tp2_mode override
    tp2_m = (c.tp2_mode or "SAME_AS_TP1").upper()
    if tp2_m == "FIXED_R":
        tp2 = entry_price + sign * (c.tp2_r * sl_dist)
    elif tp2_m == "ATR_MULT":
        tp2 = entry_price + sign * (c.tp2_atr_mult * m15_atr)

    # Ensure monotonic ordering BUY: entry < tp1 <= tp2; SELL: tp2 <= tp1 < entry
    if is_buy and tp2 < tp1:
        tp2 = tp1
    if (not is_buy) and tp2 > tp1:
        tp2 = tp1

    tp1 = round(float(tp1), digits)
    tp2 = round(float(tp2), digits)

    ok_rr, rr_msg = risk_engine.validate_trade_geometry_and_rr(
        direction=signal.direction,
        entry=entry_price,
        sl=sl_price,
        tp1=tp1,
        tp2=tp2,
        mode=mode_u,
        current_spread_price=spread_price,
        ltf_atr_14=m15_atr,
        symbol=symbol,
    )
    partial_pct = int(c.partial_pct_at_tp1) if int(c.partial_pct_at_tp1) in (0, 50, 70) else 70

    return {
        "valid": ok_rr,
        "reason": rr_msg,
        "tp1": tp1,
        "tp2": tp2,
        "tp_mode": tp_mode,
        "partial_pct_at_tp1": partial_pct,
        "targets": [round(float(v), digits) for v in ladder],
    }


def build_parameterised_trade_plan(
    signal: Signal,
    bars_by_tf: Dict[str, pd.DataFrame],
    features: Dict[str, Any],
    *,
    symbol: str = "GOLD#",
    entry_cfg: Optional[EntryRuleConfig] = None,
    sl_cfg: Optional[SLRuleConfig] = None,
    tp_cfg: Optional[TPRuleConfig] = None,
    live_quote_price: Optional[float] = None,
) -> Dict[str, Any]:
    """Assemble a complete, geometry-validated parameterised trade plan from a Strategy Signal."""
    spec = get_symbol_spec(symbol)
    digits = spec.digits if spec else 2
    spread_pts = float(features.get("spread_points") or (spec.default_spread_points if spec else 20))
    spread_price = spread_pts * get_point_size(symbol, digits=digits)

    entry_plan = compute_entry_plan(
        signal, bars_by_tf, features, cfg=entry_cfg, live_quote_price=live_quote_price, digits=digits
    )
    sl_plan = compute_stop_loss(
        signal,
        entry_plan["entry_price"],
        bars_by_tf,
        features,
        cfg=sl_cfg,
        symbol=symbol,
        spread_price=spread_price,
        digits=digits,
    )
    tp_plan = compute_targets(
        signal,
        entry_plan["entry_price"],
        sl_plan["sl"],
        bars_by_tf,
        features,
        cfg=tp_cfg,
        symbol=symbol,
        spread_price=spread_price,
        digits=digits,
    )

    valid = bool(sl_plan["spread_ok"] and tp_plan["valid"])
    reason = "OK" if valid else (tp_plan["reason"] if not tp_plan["valid"] else f"Spread {sl_plan['spread_pct_of_sl']}% of SL exceeds cap")

    return {
        "valid": valid,
        "reason": reason,
        "symbol": spec.symbol if spec else symbol.upper(),
        "strategy_id": signal.strategy_id,
        "direction": signal.direction.upper(),
        "mode": (signal.mode or "SCALP").upper(),
        "archetype": signal.archetype,
        "entry_type": entry_plan["entry_type"],
        "entry_price": entry_plan["entry_price"],
        "limit_ttl_bars": entry_plan["limit_ttl_bars"],
        "anti_chase_converted": entry_plan["anti_chase_converted"],
        "sl": sl_plan["sl"],
        "sl_mode": sl_plan["sl_mode"],
        "tp1": tp_plan["tp1"],
        "tp2": tp_plan["tp2"],
        "tp_mode": tp_plan["tp_mode"],
        "partial_pct_at_tp1": tp_plan["partial_pct_at_tp1"],
        "targets": list(tp_plan.get("targets") or []),
        "spread_price": spread_price,
        "m15_atr_14": sl_plan["m15_atr_14"],
    }


def size_position_lots(
    *,
    equity: float,
    base_risk_pct: float,
    learned_multiplier: float,
    entry_price: float,
    sl_price: float,
    symbol: str,
    max_dollar_risk: Optional[float] = 50.0,
    margin_used: float = 0.0,
    additional_margin: float = 0.0,
    max_margin_pct: float = 15.0,
) -> Tuple[bool, float, str]:
    """Plan Section 4.6 single sizing helper: base_risk_pct * clamp(mult, 0, 1) with $ cap & margin ceiling."""
    mult = clamp_adaptive_risk_multiplier(learned_multiplier)
    if mult <= 0.0:
        return False, 0.0, "ADAPTIVE_RISK_PAUSED: learned_multiplier clamped to 0.0."

    ok_m, m_msg = risk_engine.check_margin_ceiling(
        equity=equity,
        margin_used=margin_used,
        additional_required_margin=additional_margin,
        max_margin_pct=max_margin_pct,
    )
    if not ok_m:
        return False, 0.0, m_msg

    spec = get_symbol_spec(symbol)
    eff_risk_pct = float(base_risk_pct) * mult
    eff_max_dollar = (float(max_dollar_risk) * mult) if (max_dollar_risk and max_dollar_risk > 0) else None
    return risk_engine.calculate_lot_size(
        equity=equity,
        risk_pct=eff_risk_pct,
        entry_price=entry_price,
        sl_price=sl_price,
        contract_size=spec.contract_size if spec else 100.0,
        tick_size=spec.tick_size if spec else 0.01,
        tick_value=spec.tick_value if spec else 1.0,
        volume_min=spec.volume_min if spec else 0.01,
        volume_max=100.0,
        volume_step=spec.volume_step if spec else 0.01,
        max_dollar_risk=eff_max_dollar,
    )
