"""HTF Consensus Engine (H4/H2/H1), M15 Swing Target Extraction & LTF Liquidity Engine.

Phase 1 Multi-Timeframe Architecture:
- HTF Bias Consensus: H4, H2, H1 closed candles.
  * BULLISH (ONLY_BUY) only if H4+H2+H1 agree BULLISH, or H4+H1 agree BULLISH while H2 is NEUTRAL.
  * BEARISH (ONLY_SELL) only if H4+H2+H1 agree BEARISH, or H4+H1 agree BEARISH while H2 is NEUTRAL.
  * Otherwise NEUTRAL (NEUTRAL_WAIT); no new entries unless an explicit range-fade archetype passes.
- Structure & Targets: Confirmed (closed-candle) M15 fractal swings (default left=3/right=3),
  M15 equal-highs/lows (EQH/EQL), and unfilled M15 Fair Value Gap (FVG) edges.
  * TP1 = nearest M15 swing above/below entry (front-run by 0.12 * M15 ATR).
  * TP2 = next M15 swing beyond TP1 (SCALP) or next M15 swing cluster beyond TP1 (SWING),
    strictly capped by min(M15_ATR14 * N, spec.max_tp_price_distance, 0.5 * ADR14).
  * SL = beyond M1/M15 invalidation swing buffered by 0.20 * M15 ATR + spread, >= 1.2 * M15 ATR.
  * Transparent provenance dict returned for UI and Gemini constrained-choice selection.
"""

import logging
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd

from backend.app.strategy_lab.indicators import (
    atr,
    ema,
    swing_highs,
    swing_lows,
    detect_fvg,
    detect_liquidity_sweep,
)
from backend.app.core.instruments import get_symbol_spec
from backend.app.core.friction_caps import (
    SWING_H1_ATR_SL_FLOOR_MULT,
    SWING_H1_ATR_SL_MAX_MULT,
    SWING_TP1_FALLBACK_R,
    SWING_TP1_MAX_R,
    SWING_TP2_FALLBACK_R,
)
from backend.app.core.risk_engine import get_min_tp1_rr

logger = logging.getLogger(__name__)

# Unified MTF Profile (Phase 1.1)
UNIFIED_MTF_PROFILE: Dict[str, Any] = {
    "htf_bias_tfs": ["H4", "H2", "H1"],
    "structure_tf": "M15",
    "entry_tf": "M1",
}

TIMEFRAME_PROFILES: Dict[str, Dict[str, Any]] = {
    "SWING": {
        "htf_bias_tfs": ["H4", "H2", "H1"],
        "structure_tf": "M15",
        "entry_tf": "M1",
        "macro_tf": "H4",
        "zone_tf": "M15",
        "trigger_tf": "M1",
    },
    "SCALP": {
        "htf_bias_tfs": ["H4", "H2", "H1"],
        "structure_tf": "M15",
        "entry_tf": "M1",
        "macro_tf": "H1",
        "zone_tf": "M15",
        "trigger_tf": "M1",
    },
}


def evaluate_htf_directional_lock(
    df_htf: Optional[pd.DataFrame],
    mode: str = "SCALP",
    exclude_forming: bool = False,
    df_h4: Optional[pd.DataFrame] = None,
    symbol: str = "",
) -> Dict[str, Any]:
    """
    Compute strict single-TF HTF bias ('ONLY_BUY', 'ONLY_SELL', 'NEUTRAL_WAIT') from closed candles.
    """
    if df_htf is None or len(df_htf) < 55:
        return {
            "htf_bias": "NEUTRAL_WAIT",
            "reason": "Insufficient HTF bars (< 55) for EMA50 & swing pivot confirmation.",
            "structure": "INSUFFICIENT_DATA",
            "close": 0.0,
            "ema21": 0.0,
            "ema50": 0.0,
            "ema21_slope": 0.0,
        }

    df = df_htf.iloc[:-1].copy() if (exclude_forming and len(df_htf) > 55) else df_htf.copy()
    closes = df["close"].astype(float)

    ema21_series = ema(closes, 21)
    ema50_series = ema(closes, 50)

    cur_close = float(closes.iloc[-1])
    cur_ema21 = float(ema21_series.iloc[-1])
    cur_ema50 = float(ema50_series.iloc[-1])
    prev_ema21 = float(ema21_series.iloc[-3]) if len(ema21_series) >= 3 else cur_ema21
    ema21_slope = cur_ema21 - prev_ema21

    sh = swing_highs(df, left=2, right=2).dropna().tolist()
    sl = swing_lows(df, left=2, right=2).dropna().tolist()
    if len(sh) < 2 or len(sl) < 2:
        sh = swing_highs(df, left=1, right=1).dropna().tolist()
        sl = swing_lows(df, left=1, right=1).dropna().tolist()

    if len(sh) < 2 or len(sl) < 2:
        return {
            "htf_bias": "NEUTRAL_WAIT",
            "reason": "Insufficient confirmed HTF swing pivots (need >= 2 highs & >= 2 lows).",
            "structure": "UNDEFINED",
            "close": cur_close,
            "ema21": cur_ema21,
            "ema50": cur_ema50,
            "ema21_slope": ema21_slope,
        }

    hh = sh[-1] > sh[-2]
    hl = sl[-1] > sl[-2]
    lh = sh[-1] < sh[-2]
    ll = sl[-1] < sl[-2]

    is_bull_structure = hh and hl
    is_bear_structure = lh and ll

    if is_bull_structure and cur_close > cur_ema50 and cur_ema21 > cur_ema50 and ema21_slope > 0:
        return {
            "htf_bias": "ONLY_BUY",
            "reason": f"HH+HL confirmed ({sh[-2]:.5f}->{sh[-1]:.5f}, {sl[-2]:.5f}->{sl[-1]:.5f}), close > EMA50 & EMA21 > EMA50 (+slope).",
            "structure": "HH_HL",
            "close": cur_close,
            "ema21": cur_ema21,
            "ema50": cur_ema50,
            "ema21_slope": ema21_slope,
            "last_highs": sh[-2:],
            "last_lows": sl[-2:],
        }

    if is_bear_structure and cur_close < cur_ema50 and cur_ema21 < cur_ema50 and ema21_slope < 0:
        if symbol.upper().startswith("GOLD") and df_h4 is not None and len(df_h4) >= 55:
            h4_bars = df_h4.iloc[:-1] if (exclude_forming and len(df_h4) > 55) else df_h4
            h4_closes = h4_bars["close"].astype(float)
            h4_ema50 = float(ema(h4_closes, 50).iloc[-1])
            h4_close = float(h4_closes.iloc[-1])
            if h4_close >= h4_ema50:
                return {
                    "htf_bias": "NEUTRAL_WAIT",
                    "reason": f"GOLD# dual HTF block: H4 close ({h4_close:.2f}) >= H4_EMA50 ({h4_ema50:.2f}) while H1 dips.",
                    "structure": "H4_BULL_H1_DIP",
                    "close": cur_close,
                    "ema21": cur_ema21,
                    "ema50": cur_ema50,
                    "ema21_slope": ema21_slope,
                    "last_highs": sh[-2:],
                    "last_lows": sl[-2:],
                }

        return {
            "htf_bias": "ONLY_SELL",
            "reason": f"LH+LL confirmed ({sh[-2]:.5f}->{sh[-1]:.5f}, {sl[-2]:.5f}->{sl[-1]:.5f}), close < EMA50 & EMA21 < EMA50 (-slope).",
            "structure": "LH_LL",
            "close": cur_close,
            "ema21": cur_ema21,
            "ema50": cur_ema50,
            "ema21_slope": ema21_slope,
            "last_highs": sh[-2:],
            "last_lows": sl[-2:],
        }

    struct_label = "HH_HL" if is_bull_structure else ("LH_LL" if is_bear_structure else "MIXED_PIVOTS")
    return {
        "htf_bias": "NEUTRAL_WAIT",
        "reason": f"HTF divergence ({struct_label}, close={cur_close:.5f}, EMA21={cur_ema21:.5f}, EMA50={cur_ema50:.5f}, slope={ema21_slope:.5f}).",
        "structure": struct_label,
        "close": cur_close,
        "ema21": cur_ema21,
        "ema50": cur_ema50,
        "ema21_slope": ema21_slope,
        "last_highs": sh[-2:],
        "last_lows": sl[-2:],
    }


def _classify_single_tf_bias(
    df: Optional[pd.DataFrame],
    exclude_forming: bool = True,
) -> Dict[str, Any]:
    """Classify a single HTF DataFrame into BULLISH, BEARISH, or NEUTRAL."""
    if df is None or len(df) < 25:
        return {"bias": "NEUTRAL", "reason": "Insufficient bars (<25)", "close": 0.0, "ema21": 0.0, "ema50": 0.0}

    bars = df.iloc[:-1].copy() if (exclude_forming and len(df) > 25) else df.copy()
    closes = bars["close"].astype(float)
    e21 = ema(closes, 21)
    e50 = ema(closes, 50) if len(closes) >= 50 else ema(closes, min(34, len(closes)))

    c = float(closes.iloc[-1])
    v21 = float(e21.iloc[-1])
    v50 = float(e50.iloc[-1])
    prev21 = float(e21.iloc[-3]) if len(e21) >= 3 else v21
    slope = v21 - prev21

    # Also check strict pivot lock when >= 55 bars are available
    if len(bars) >= 55:
        lock = evaluate_htf_directional_lock(bars, exclude_forming=False)
        if lock["htf_bias"] == "ONLY_BUY":
            return {"bias": "BULLISH", "reason": lock["reason"], "close": c, "ema21": v21, "ema50": v50}
        if lock["htf_bias"] == "ONLY_SELL":
            return {"bias": "BEARISH", "reason": lock["reason"], "close": c, "ema21": v21, "ema50": v50}

    if c > v21 > v50 and slope > 0:
        return {"bias": "BULLISH", "reason": "Close > EMA21 > EMA50 (+slope)", "close": c, "ema21": v21, "ema50": v50}
    if c < v21 < v50 and slope < 0:
        return {"bias": "BEARISH", "reason": "Close < EMA21 < EMA50 (-slope)", "close": c, "ema21": v21, "ema50": v50}
    return {"bias": "NEUTRAL", "reason": "Mixed EMA/price alignment", "close": c, "ema21": v21, "ema50": v50}


# Trend-quality filter (one definition, used by the scan, the M1 watcher, the gate chain and PIPELINE_REPLAY).
# Kaufman efficiency ratio of the last 20 closed H1 bars: 1.0 = straight line, 0.0 = pure noise.
H1_EFFICIENCY_LOOKBACK = 20
MIN_H1_EFFICIENCY_RATIO = 0.25


def compute_h1_structure_state(df_h1: Optional[pd.DataFrame], exclude_forming: bool = True) -> Dict[str, Any]:
    """
    Latest H1 break of structure (BOS) and trend efficiency, from closed bars only.

    A swing high/low is confirmed 3 bars after it prints. `bos_direction` is the side of the last confirmed swing
    that a bar closed through; `last_bull_bos_utc` / `last_bear_bos_utc` are the close times of the most recent
    crossing on each side (used by the re-entry guard to require a *fresh* break after a loss).
    """
    out: Dict[str, Any] = {
        "bos_direction": "NONE",
        "last_bull_bos_utc": None,
        "last_bear_bos_utc": None,
        "efficiency_ratio": None,
        "is_chop": False,
    }
    if df_h1 is None or len(df_h1) < H1_EFFICIENCY_LOOKBACK + 5:
        return out
    bars = df_h1.iloc[:-1] if exclude_forming else df_h1
    h = bars["high"].to_numpy(dtype=float)
    l = bars["low"].to_numpy(dtype=float)
    c = bars["close"].to_numpy(dtype=float)
    k = 3
    sw_hi: Optional[float] = None
    sw_lo: Optional[float] = None
    bull_i: Optional[int] = None
    bear_i: Optional[int] = None
    for i in range(len(c)):
        j = i - k
        if j >= k:
            if h[j] == h[j - k : i + 1].max():
                sw_hi = h[j]
            if l[j] == l[j - k : i + 1].min():
                sw_lo = l[j]
        if sw_hi is not None and c[i] > sw_hi:
            out["bos_direction"] = "BULLISH"
            if i == 0 or c[i - 1] <= sw_hi:
                bull_i = i
        elif sw_lo is not None and c[i] < sw_lo:
            out["bos_direction"] = "BEARISH"
            if i == 0 or c[i - 1] >= sw_lo:
                bear_i = i

    if "time" in bars.columns:
        times = pd.to_datetime(bars["time"], utc=True)
        one_h = pd.Timedelta(hours=1)
        if bull_i is not None:
            out["last_bull_bos_utc"] = (times.iloc[bull_i] + one_h).to_pydatetime().isoformat()
        if bear_i is not None:
            out["last_bear_bos_utc"] = (times.iloc[bear_i] + one_h).to_pydatetime().isoformat()

    n = H1_EFFICIENCY_LOOKBACK
    path = float(abs(c[-n:] - c[-n - 1 : -1]).sum())
    er = float(abs(c[-1] - c[-n - 1]) / path) if path > 0 else 0.0
    out["efficiency_ratio"] = round(er, 3)
    out["is_chop"] = er < MIN_H1_EFFICIENCY_RATIO
    return out


def compute_htf_bias_consensus(
    df_h4: Optional[pd.DataFrame],
    df_h2: Optional[pd.DataFrame],
    df_h1: Optional[pd.DataFrame],
    exclude_forming: bool = True,
    symbol: str = "",
) -> Dict[str, Any]:
    """
    Phase 1.1 HTF Consensus Engine (H4 / H2 / H1):
    - BULLISH (ONLY_BUY) only if (H4, H2, H1) are all BULLISH OR (H4, H1 are BULLISH and H2 is NEUTRAL).
    - BEARISH (ONLY_SELL) only if (H4, H2, H1) are all BEARISH OR (H4, H1 are BEARISH and H2 is NEUTRAL).
    - Otherwise NEUTRAL (NEUTRAL_WAIT): no new entries allowed unless an explicit RANGE_EXTREME_FADE passes.
    - A directional consensus is downgraded to NEUTRAL when the last H1 break of structure points the other way
      (the trend just failed). Use `consensus_for_mode` to add the SWING chop filter.
    """
    r_h4 = _classify_single_tf_bias(df_h4, exclude_forming=exclude_forming)
    r_h2 = _classify_single_tf_bias(df_h2, exclude_forming=exclude_forming)
    r_h1 = _classify_single_tf_bias(df_h1, exclude_forming=exclude_forming)

    b4, b2, b1 = r_h4["bias"], r_h2["bias"], r_h1["bias"]

    if b4 == "BULLISH" and b1 == "BULLISH" and b2 in ("BULLISH", "NEUTRAL"):
        consensus = "BULLISH"
        htf_bias = "ONLY_BUY"
        reason = f"HTF consensus BULLISH (H4={b4}, H2={b2}, H1={b1})."
    elif b4 == "BEARISH" and b1 == "BEARISH" and b2 in ("BEARISH", "NEUTRAL"):
        consensus = "BEARISH"
        htf_bias = "ONLY_SELL"
        reason = f"HTF consensus BEARISH (H4={b4}, H2={b2}, H1={b1})."
    else:
        consensus = "NEUTRAL"
        htf_bias = "NEUTRAL_WAIT"
        reason = f"No HTF consensus (H4={b4}, H2={b2}, H1={b1}); new entries blocked except range-fade."

    trend_direction = consensus
    structure = compute_h1_structure_state(df_h1, exclude_forming=exclude_forming)
    if consensus != "NEUTRAL":
        bos = structure["bos_direction"]
        if bos != "NONE" and bos != consensus:
            reason = (
                f"H1 broke structure {bos} against the {consensus} trend "
                f"(H4={b4}, H2={b2}, H1={b1}); new entries blocked."
            )
            consensus, htf_bias = "NEUTRAL", "NEUTRAL_WAIT"

    return {
        "symbol": symbol,
        "trend_direction": trend_direction,
        "h1_structure": structure,
        "consensus": consensus,
        "htf_bias": htf_bias,
        "per_tf": {"H4": b4, "H2": b2, "H1": b1},
        "details": {"H4": r_h4, "H2": r_h2, "H1": r_h1},
        "reason": reason,
    }


def consensus_for_mode(htf_cons: Optional[Dict[str, Any]], mode: str) -> str:
    """Tradeable HTF direction for a mode: the shared consensus, and NEUTRAL for SWING while H1 is choppy.

    The chop veto is SWING-only: in the Dec 2026 200-day replay it reduced SWING losses, but only cost SCALP trades.
    """
    cons = htf_cons or {}
    if (mode or "").upper() == "SWING" and (cons.get("h1_structure") or {}).get("is_chop"):
        return "NEUTRAL"
    return str(cons.get("consensus") or "NEUTRAL").upper()


def check_liquidity_swipe_and_displacement(
    df_ltf: Optional[pd.DataFrame],
    direction: str,
    lookback: int = 20,
    exclude_forming: bool = False,
) -> Dict[str, Any]:
    """
    Require internal LTF liquidity sweep + displacement/rejection candle confirmation.
    """
    if df_ltf is None or len(df_ltf) < lookback + 3:
        return {"confirmed": False, "reason": "Insufficient LTF bars for liquidity swipe confirmation."}

    df = df_ltf.iloc[:-1].copy() if (exclude_forming and len(df_ltf) > lookback + 3) else df_ltf.copy()
    sweeps = detect_liquidity_sweep(df, lookback=lookback)
    recent_sweeps = sweeps.iloc[-3:].tolist()

    dir_u = direction.upper()
    has_sweep = (1 in recent_sweeps) if dir_u == "BUY" else (-1 in recent_sweeps)

    last_bar = df.iloc[-1]
    o = float(last_bar["open"])
    h = float(last_bar["high"])
    l = float(last_bar["low"])
    c = float(last_bar["close"])
    total_range = max(1e-9, h - l)
    body = abs(c - o)
    body_pct = body / total_range

    if dir_u == "BUY":
        lower_wick = min(o, c) - l
        wick_pct = lower_wick / total_range
        dir_close_ok = c > o
    else:
        upper_wick = h - max(o, c)
        wick_pct = upper_wick / total_range
        dir_close_ok = c < o

    candle_ok = dir_close_ok and (body_pct >= 0.60 or wick_pct >= 0.55)
    confirmed = bool(has_sweep and candle_ok)
    return {
        "confirmed": confirmed,
        "has_sweep": has_sweep,
        "candle_ok": candle_ok,
        "body_pct": round(body_pct * 100.0, 1),
        "rejection_wick_pct": round(wick_pct * 100.0, 1),
        "reason": "OK" if confirmed else f"Missing {'liquidity sweep' if not has_sweep else 'displacement/rejection candle'} ({body_pct*100:.0f}% body, {wick_pct*100:.0f}% wick).",
    }


def check_htf_counter_trend_gate(
    symbol: str,
    proposed_direction: str,
    htf_bias: str,
    setup_archetype: str = "NONE",
    mode: str = "SCALP",
) -> Tuple[bool, str]:
    """Deterministic BLOCK_HTF_COUNTER_TREND gate.

    Both modes need a directional H4/H1 consensus. NEUTRAL only admits an explicit RANGE_EXTREME_FADE. (SWING used
    to be let through on NEUTRAL at half risk, which made the slower style the *less* filtered one.)
    """
    bias = (htf_bias or "NEUTRAL_WAIT").upper()
    dir_u = (proposed_direction or "").upper()
    arch_u = (setup_archetype or "NONE").upper()

    if bias in ("NEUTRAL_WAIT", "NEUTRAL"):
        if arch_u == "RANGE_EXTREME_FADE":
            return True, "ALLOWED_RANGE_EXTREME_FADE"
        return False, f"BLOCK_HTF_COUNTER_TREND: {symbol} {dir_u} blocked — HTF bias is {bias}."
    if dir_u == "BUY" and bias not in ("ONLY_BUY", "BULLISH"):
        return False, f"BLOCK_HTF_COUNTER_TREND: {symbol} BUY blocked under {bias}."
    if dir_u == "SELL" and bias not in ("ONLY_SELL", "BEARISH"):
        return False, f"BLOCK_HTF_COUNTER_TREND: {symbol} SELL blocked under {bias}."
    return True, "OK"


def compute_adr_14(df_d1: Optional[pd.DataFrame]) -> Tuple[float, float]:
    """Compute 14-day Average Daily Range (ADR-14) and today's ADR used percentage."""
    if df_d1 is None or len(df_d1) < 2:
        return 0.0, 0.0

    highs = df_d1["high"].astype(float)
    lows = df_d1["low"].astype(float)
    ranges = (highs - lows).abs()

    closed_ranges = ranges.iloc[:-1] if len(ranges) > 2 else ranges
    window = closed_ranges.tail(14)
    adr_14 = float(window.mean()) if len(window) > 0 else 0.0

    today_range = float(ranges.iloc[-1])
    adr_used_pct = round((today_range / adr_14) * 100.0, 1) if adr_14 > 0 else 0.0
    return adr_14, min(200.0, max(0.0, adr_used_pct))


def _extract_m15_structural_candidates(
    m15_bars: pd.DataFrame,
    is_buy: bool,
    entry: float,
    m15_atr: float,
    front_run: float,
    fractal_left: int = 3,
    fractal_right: int = 3,
    digits: int = 2,
    tf_label: str = "M15",
) -> List[Dict[str, Any]]:
    """
    Extract confirmed (closed-candle) M15 structural target candidates:
    1. Confirmed M15 fractal swing highs/lows (left=3/right=3, fallback 2/2 if sparse)
    2. M15 equal highs / equal lows (EQH / EQL clustered within 0.15 * M15 ATR)
    3. Unfilled M15 FVG edges ahead of entry
    """
    candidates: List[Dict[str, Any]] = []
    if m15_bars is None or len(m15_bars) < 7:
        return candidates

    times = m15_bars["time"].tolist() if "time" in m15_bars.columns else [None] * len(m15_bars)

    # 1. Fractal swings
    pivots = swing_highs(m15_bars, left=fractal_left, right=fractal_right) if is_buy else swing_lows(m15_bars, left=fractal_left, right=fractal_right)
    valid_piv = pivots.dropna()
    if len(valid_piv) < 2 and fractal_left > 2:
        pivots = swing_highs(m15_bars, left=2, right=2) if is_buy else swing_lows(m15_bars, left=2, right=2)
        valid_piv = pivots.dropna()

    raw_swings: List[Tuple[int, float, Any]] = []
    for idx_pos, (row_idx, raw_val) in enumerate(valid_piv.items()):
        v = float(raw_val)
        pos = m15_bars.index.get_loc(row_idx) if row_idx in m15_bars.index else idx_pos
        if isinstance(pos, slice):
            pos = pos.start or 0
        t_str = str(times[pos]) if (isinstance(pos, int) and 0 <= pos < len(times) and times[pos] is not None) else None
        raw_swings.append((int(pos) if isinstance(pos, int) else idx_pos, v, t_str))

    # Detect Equal Highs / Equal Lows (EQH/EQL) within 0.15 * M15 ATR (O(S log S) exact equivalent)
    eq_tol = max(0.15 * m15_atr, 10 ** (-digits))
    eq_indices = set()
    if len(raw_swings) >= 2:
        order = sorted(range(len(raw_swings)), key=lambda idx: raw_swings[idx][1])
        for k in range(len(order) - 1):
            i_idx, j_idx = order[k], order[k + 1]
            if abs(raw_swings[j_idx][1] - raw_swings[i_idx][1]) <= eq_tol:
                eq_indices.add(i_idx)
                eq_indices.add(j_idx)

    for idx_s, (bar_pos, raw_v, t_str) in enumerate(raw_swings):
        adj = (raw_v - front_run) if is_buy else (raw_v + front_run)
        if (is_buy and adj > entry) or ((not is_buy) and adj < entry):
            src = ("M15_EQH" if is_buy else "M15_EQL") if idx_s in eq_indices else ("M15_SWING_HIGH" if is_buy else "M15_SWING_LOW")
            candidates.append({
                "price": round(adj, digits),
                "raw_level": round(raw_v, digits),
                "source": src,
                "bar_index": bar_pos,
                "bar_time": t_str,
                "distance": round(abs(adj - entry), digits),
            })

    # 2. Unfilled M15 FVG edges ahead of entry (vectorized suffix-max/min, bit-for-bit identical)
    try:
        fvg_df = detect_fvg(m15_bars)
        if fvg_df is not None and not fvg_df.empty:
            import numpy as _np
            highs_arr = m15_bars["high"].to_numpy(dtype=float)
            lows_arr = m15_bars["low"].to_numpy(dtype=float)
            n_bars = len(m15_bars)
            fvg_top = fvg_df["fvg_top"].to_numpy(dtype=float)
            fvg_bot = fvg_df["fvg_bottom"].to_numpy(dtype=float)
            fvg_size = _np.abs(fvg_top - fvg_bot)
            if is_buy:
                flag = fvg_df["fvg_bearish"].to_numpy(dtype=bool)
                suffix_max = _np.maximum.accumulate(highs_arr[::-1])[::-1]
                valid_idx = _np.flatnonzero(flag & (fvg_size >= (0.25 * m15_atr)) & (fvg_bot > entry))
                for pos in valid_idx:
                    if pos < 2:
                        continue
                    edge = float(fvg_bot[pos])
                    if pos + 1 >= n_bars or float(suffix_max[pos + 1]) < edge:
                        adj = edge - front_run
                        if adj > entry:
                            t_str = str(times[pos]) if times[pos] is not None else None
                            candidates.append({
                                "price": round(adj, digits),
                                "raw_level": round(edge, digits),
                                "source": "M15_UNFILLED_FVG_EDGE",
                                "bar_index": int(pos),
                                "bar_time": t_str,
                                "distance": round(abs(adj - entry), digits),
                            })
            else:
                flag = fvg_df["fvg_bullish"].to_numpy(dtype=bool)
                suffix_min = _np.minimum.accumulate(lows_arr[::-1])[::-1]
                valid_idx = _np.flatnonzero(flag & (fvg_size >= (0.25 * m15_atr)) & (fvg_top < entry))
                for pos in valid_idx:
                    if pos < 2:
                        continue
                    edge = float(fvg_top[pos])
                    if pos + 1 >= n_bars or float(suffix_min[pos + 1]) > edge:
                        adj = edge + front_run
                        if adj < entry:
                            t_str = str(times[pos]) if times[pos] is not None else None
                            candidates.append({
                                "price": round(adj, digits),
                                "raw_level": round(edge, digits),
                                "source": "M15_UNFILLED_FVG_EDGE",
                                "bar_index": int(pos),
                                "bar_time": t_str,
                                "distance": round(abs(adj - entry), digits),
                            })
    except Exception:
        pass

    # Deduplicate close levels (within 0.10 * m15_atr), preferring EQH/EQL > SWING > FVG
    priority = {"M15_EQH": 0, "M15_EQL": 0, "M15_SWING_HIGH": 1, "M15_SWING_LOW": 1, "M15_UNFILLED_FVG_EDGE": 2}
    candidates.sort(key=lambda x: (x["distance"], priority.get(x["source"], 9)))
    deduped: List[Dict[str, Any]] = []
    dedup_tol = max(0.10 * m15_atr, 10 ** (-digits))
    for cand in candidates:
        if tf_label != "M15":
            cand["source"] = str(cand["source"]).replace("M15_", f"{tf_label}_", 1)
        if not deduped or abs(cand["price"] - deduped[-1]["price"]) > dedup_tol:
            deduped.append(cand)

    return deduped


def compute_short_horizon_targets(
    symbol: str,
    direction: str,
    entry: float,
    mode: str = "SCALP",
    df_trigger: Optional[pd.DataFrame] = None,
    df_m15: Optional[pd.DataFrame] = None,
    df_m5: Optional[pd.DataFrame] = None,
    df_m1: Optional[pd.DataFrame] = None,
    df_h1: Optional[pd.DataFrame] = None,
    df_h4: Optional[pd.DataFrame] = None,
    df_d1: Optional[pd.DataFrame] = None,
    exclude_forming: bool = False,
    spread_price: float = 0.0,
    fractal_left: int = 3,
    fractal_right: int = 3,
    max_atr_mult_n: float = 6.0,
    min_rr: Optional[float] = None,
    sl_mode: str = "M15_STRUCTURE",
    swing_h1_atr_floor_mult: float = SWING_H1_ATR_SL_FLOOR_MULT,
    tp1_selection: str = "FIRST_VALID",
) -> Dict[str, Any]:
    """
    Phase 1.2 M15-Swing-Based Target & Structural SL Engine:
    - Targets come strictly from confirmed M15 fractal swings (left=3/right=3), EQH/EQL, and unfilled M15 FVGs.
    - BUY: TP1 = nearest M15 swing high above entry - (0.12 * M15 ATR); TP2 = next M15 swing high beyond TP1.
      (SWING picks the next swing cluster beyond TP1 if available, still strictly capped.)
    - SELL: mirrored.
    - Hard cap on TP2 distance: min(M15_ATR14 * N, spec.max_tp_price_distance, 0.5 * ADR14).
    - SL: beyond M1/M15 invalidation swing buffered by 0.20 * M15 ATR + spread; min 1.2 * M15 ATR.
    - SWING with H1 bars is sized on H1, not M15: the stop goes beyond the last confirmed H1 swing + 0.20 * H1 ATR,
      never tighter than `swing_h1_atr_floor_mult` * H1 ATR nor wider than SWING_H1_ATR_SL_MAX_MULT * H1 ATR. TP1 is
      the nearest H1/H4 swing that clears min R:R (else SWING_TP1_FALLBACK_R), TP2 the next one (else
      SWING_TP2_FALLBACK_R), capped by 1.0 * ADR14 and the symbol cap. Position size shrinks with the wider stop,
      so the money at risk does not change.
    - TP1 selection: "FIRST_VALID" (default) takes the nearest M15 structural candidate inside the hard cap that
      clears min_rr net of spread (micro-swings a few points away are skipped and listed in `tp1_skipped_levels`);
      "NEAREST" keeps the legacy nearest-swing behaviour.
    - If TP1 net R:R < min_rr, sets valid_target=False so caller transitions to WAIT/PRE_TRIGGER.
    """
    spec = get_symbol_spec(symbol)
    digits = spec.digits if spec else 2
    dir_u = (direction or "BUY").upper()
    is_buy = dir_u == "BUY"
    mode_u = (mode or "SCALP").upper()

    def _bars(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
        if df is None or len(df) < 5:
            return df
        return df.iloc[:-1].copy() if exclude_forming else df.copy()

    # Structure TF is M15 (fallback to df_trigger / df_h1 only if caller didn't pass df_m15)
    m15_bars = _bars(df_m15 if df_m15 is not None else df_trigger)
    m5_bars = _bars(df_m5)
    m1_bars = _bars(df_m1)
    h1_bars = _bars(df_h1)
    h4_bars = _bars(df_h4)
    sl_mode_u = (sl_mode or "M15_STRUCTURE").upper()
    if sl_mode_u not in ("M15_STRUCTURE", "M5_ATR", "M1_SWEEP"):
        sl_mode_u = "M15_STRUCTURE"

    # 1. M15 ATR(14)
    m15_atr = 0.0
    for cand_df in (m15_bars, h1_bars, h4_bars):
        if cand_df is not None and len(cand_df) >= 15:
            atr_s = atr(cand_df, 14)
            val = float(atr_s.iloc[-1]) if not pd.isna(atr_s.iloc[-1]) else 0.0
            if val > 0:
                m15_atr = val
                break
    if m15_atr <= 0:
        m15_atr = max(entry * 0.002, 1e-5)

    # 2. ADR(14) & ADR Used %
    adr_14, adr_used_pct = compute_adr_14(df_d1)
    if adr_14 <= 0 and h4_bars is not None and len(h4_bars) >= 15:
        h4_atr_s = atr(h4_bars, 14)
        h4_atr = float(h4_atr_s.iloc[-1]) if not pd.isna(h4_atr_s.iloc[-1]) else 0.0
        adr_14 = h4_atr * 2.5 if h4_atr > 0 else m15_atr * 8.0

    # 3. Structural SL according to configurable sl_mode (Phase 4.1: M15_STRUCTURE default unchanged, M5_ATR, M1_SWEEP)
    if sl_mode_u == "M5_ATR":
        m5_atr = 0.0
        if m5_bars is not None and len(m5_bars) >= 15:
            m5_atr_s = atr(m5_bars, 14)
            v_m5 = float(m5_atr_s.iloc[-1]) if not pd.isna(m5_atr_s.iloc[-1]) else 0.0
            if v_m5 > 0:
                m5_atr = v_m5
        if m5_atr <= 0:
            m5_atr = 0.55 * m15_atr
        min_sl_dist = max(1.0 * m5_atr, 0.45 * m15_atr)
        sl_buffer = (0.15 * m5_atr) + max(0.0, float(spread_price))
        candidate_sl = (entry - min_sl_dist) if is_buy else (entry + min_sl_dist)
        sl_source = "M5_ATR_FLOOR_1.0X"
        search_tfs = (
            ("M1_INVALIDATION_SWING", m1_bars, 2, 2),
            ("M5_INVALIDATION_SWING", m5_bars, 2, 2),
            ("M15_INVALIDATION_SWING_L2", m15_bars, 2, 2),
        )
    elif sl_mode_u == "M1_SWEEP":
        min_sl_dist = max(0.35 * m15_atr, max(0.0, float(spread_price)) * 3.0)
        sl_buffer = (0.10 * m15_atr) + max(0.0, float(spread_price))
        candidate_sl = (entry - min_sl_dist) if is_buy else (entry + min_sl_dist)
        sl_source = "M1_SWEEP_FLOOR_0.35X"
        if m1_bars is not None and len(m1_bars) >= 5:
            recent_m1 = m1_bars.tail(8)
            if is_buy:
                wick_low = float(recent_m1["low"].min())
                if wick_low < entry:
                    struct_sl = wick_low - sl_buffer
                    if (entry - struct_sl) >= min_sl_dist:
                        candidate_sl = struct_sl
                        sl_source = f"M1_SWEEP_WICK ({round(wick_low, digits)})"
            else:
                wick_high = float(recent_m1["high"].max())
                if wick_high > entry:
                    struct_sl = wick_high + sl_buffer
                    if (struct_sl - entry) >= min_sl_dist:
                        candidate_sl = struct_sl
                        sl_source = f"M1_SWEEP_WICK ({round(wick_high, digits)})"
        search_tfs = ()
    else:
        min_sl_dist = 1.2 * m15_atr
        sl_buffer = (0.20 * m15_atr) + max(0.0, float(spread_price))
        candidate_sl = (entry - min_sl_dist) if is_buy else (entry + min_sl_dist)
        sl_source = "M15_ATR_FLOOR_1.2X"
        search_tfs = (
            ("M1_INVALIDATION_SWING", m1_bars, 2, 2),
            ("M15_INVALIDATION_SWING", m15_bars, fractal_left, fractal_right),
            ("M15_INVALIDATION_SWING_L2", m15_bars, 2, 2),
        )

    # SWING stop floor on the H1 ATR (applies to every sl_mode; the structural search below must clear it too)
    h1_atr = 0.0
    if h1_bars is not None and len(h1_bars) >= 15:
        h1_atr_s = atr(h1_bars, 14)
        h1_atr = float(h1_atr_s.iloc[-1]) if not pd.isna(h1_atr_s.iloc[-1]) else 0.0
    if mode_u == "SWING" and float(swing_h1_atr_floor_mult or 0.0) > 0 and h1_atr > 0:
        swing_floor = float(swing_h1_atr_floor_mult) * h1_atr
        if swing_floor > min_sl_dist:
            min_sl_dist = swing_floor
            if abs(entry - candidate_sl) < min_sl_dist:
                candidate_sl = (entry - min_sl_dist) if is_buy else (entry + min_sl_dist)
                sl_source = f"SWING_H1_ATR_FLOOR_{float(swing_h1_atr_floor_mult):g}X"
    use_h1_swing_geometry = mode_u == "SWING" and h1_atr > 0
    if use_h1_swing_geometry:
        search_tfs = ()
        piv = swing_lows(h1_bars, left=3, right=3) if is_buy else swing_highs(h1_bars, left=3, right=3)
        levels = [float(p) for p in piv.dropna().tolist() if (float(p) < entry if is_buy else float(p) > entry)]
        if levels:
            struct_dist = abs(entry - levels[-1]) + 0.20 * h1_atr + max(0.0, float(spread_price))
            if struct_dist > min_sl_dist:
                capped = min(struct_dist, max(min_sl_dist, SWING_H1_ATR_SL_MAX_MULT * h1_atr))
                candidate_sl = (entry - capped) if is_buy else (entry + capped)
                sl_source = f"H1_INVALIDATION_SWING ({round(levels[-1], digits)})" + (
                    "" if capped >= struct_dist else f" capped {SWING_H1_ATR_SL_MAX_MULT:g}x H1 ATR"
                )

    for src_label, src_df, l_bars, r_bars in search_tfs:
        if src_df is None or len(src_df) < 8:
            continue
        if is_buy:
            lows = swing_lows(src_df, left=l_bars, right=r_bars).dropna().tolist()
            valid_lows = [float(p) for p in lows if float(p) < entry]
            if valid_lows:
                struct_sl = valid_lows[-1] - sl_buffer
                if (entry - struct_sl) >= min_sl_dist:
                    candidate_sl = struct_sl
                    sl_source = f"{src_label} ({round(valid_lows[-1], digits)})"
                    break
        else:
            highs = swing_highs(src_df, left=l_bars, right=r_bars).dropna().tolist()
            valid_highs = [float(p) for p in highs if float(p) > entry]
            if valid_highs:
                struct_sl = valid_highs[-1] + sl_buffer
                if (struct_sl - entry) >= min_sl_dist:
                    candidate_sl = struct_sl
                    sl_source = f"{src_label} ({round(valid_highs[-1], digits)})"
                    break

    sl_dist = abs(entry - candidate_sl)
    front_run = 0.12 * m15_atr  # 0.10 to 0.15 x M15 ATR

    # 4. Extract M15 Swing / EQH-EQL / Unfilled FVG Target Candidates
    m15_candidates = _extract_m15_structural_candidates(
        m15_bars=m15_bars if m15_bars is not None else h1_bars,
        is_buy=is_buy,
        entry=entry,
        m15_atr=m15_atr,
        front_run=front_run,
        fractal_left=fractal_left,
        fractal_right=fractal_right,
        digits=digits,
    )

    if use_h1_swing_geometry:
        m15_candidates = _extract_m15_structural_candidates(
            m15_bars=h1_bars, is_buy=is_buy, entry=entry, m15_atr=h1_atr, front_run=0.12 * h1_atr,
            digits=digits, tf_label="H1",
        )
        if h4_bars is not None and len(h4_bars) >= 15:
            m15_candidates += _extract_m15_structural_candidates(
                m15_bars=h4_bars, is_buy=is_buy, entry=entry, m15_atr=h1_atr, front_run=0.12 * h1_atr,
                digits=digits, tf_label="H4",
            )
            m15_candidates.sort(key=lambda c: c["distance"])

    # 5. Hard Cap Calculation: min(M15_ATR14 * N, spec.max_tp_price_distance, 0.5 * ADR14)
    caps_map: Dict[str, float] = {}
    atr_cap = float(max_atr_mult_n) * m15_atr
    if atr_cap > 0 and not use_h1_swing_geometry:
        caps_map[f"M15_ATR_x{max_atr_mult_n:g}"] = round(atr_cap, digits)
    if adr_14 > 0:
        if use_h1_swing_geometry:
            caps_map["ADR14_1.0X"] = round(adr_14, digits)
        else:
            caps_map["ADR14_0.5X"] = round(0.5 * adr_14, digits)
    if spec:
        if getattr(spec, "max_tp_price_distance", 0.0) > 0:
            caps_map["SPEC_MAX_TP_DIST"] = round(float(spec.max_tp_price_distance), digits)
        elif getattr(spec, "max_tp_usd_per_lot", 0.0) > 0 and spec.tick_value > 0 and spec.tick_size > 0:
            caps_map["SPEC_MAX_TP_USD"] = round((float(spec.max_tp_usd_per_lot) / spec.tick_value) * spec.tick_size, digits)

    hard_ceiling_dist = min(caps_map.values()) if caps_map else max(sl_dist * 3.0, m15_atr * 4.0)
    caps_applied: List[str] = []
    was_clamped = False

    # Select TP1 and TP2 from confirmed M15 swings / EQH-EQL first (unfilled FVG edges as supplementary candidates)
    eff_min_rr = float(min_rr) if min_rr is not None else get_min_tp1_rr(mode_u)

    swing_only_cands = [c for c in m15_candidates if not c["source"].endswith("_UNFILLED_FVG_EDGE")]
    primary_cands = swing_only_cands if swing_only_cands else m15_candidates

    tp1_skipped_levels: List[float] = []
    if (tp1_selection or "FIRST_VALID").upper() == "FIRST_VALID" and sl_dist > 0 and primary_cands:
        # Nearest M15 structure inside the hard cap that pays min_rr after spread; micro-swings are skipped.
        sp_ded = max(0.0, float(spread_price))
        start_idx = 0
        for i_c, c in enumerate(primary_cands):
            if c["distance"] > hard_ceiling_dist:
                break
            if (c["distance"] - sp_ded) / sl_dist >= (eff_min_rr - 1e-4):
                start_idx = i_c
                break
        tp1_skipped_levels = [c["price"] for c in primary_cands[:start_idx]]
        primary_cands = primary_cands[start_idx:]

    tp1_cand = primary_cands[0] if len(primary_cands) >= 1 else None
    if mode_u == "SWING" and len(primary_cands) >= 3:
        # SWING: next M15 swing cluster beyond the first (index 2 if within cap, else index 1)
        tp2_cand = primary_cands[2] if primary_cands[2]["distance"] <= hard_ceiling_dist else primary_cands[1]
    elif len(primary_cands) >= 2:
        tp2_cand = primary_cands[1]
    else:
        tp2_cand = tp1_cand

    if use_h1_swing_geometry and sl_dist > 0:
        sp_ded = max(0.0, float(spread_price))
        in_band = [
            c for c in swing_only_cands
            if eff_min_rr - 1e-4 <= (c["distance"] - sp_ded) / sl_dist
            and c["distance"] <= min(SWING_TP1_MAX_R * sl_dist, hard_ceiling_dist)
        ]
        tp1_cand = in_band[0] if in_band else None
        tp1_skipped_levels = [c["price"] for c in swing_only_cands if in_band and c["distance"] < in_band[0]["distance"]]
        tp1_dist = tp1_cand["distance"] if tp1_cand else SWING_TP1_FALLBACK_R * sl_dist + sp_ded
        beyond = [c for c in swing_only_cands if c["distance"] >= max(tp1_dist, SWING_TP1_MAX_R * sl_dist) + 0.25 * sl_dist]
        tp2_cand = beyond[0] if beyond and beyond[0]["distance"] <= hard_ceiling_dist else None

    if tp1_cand is not None:
        tp1 = float(tp1_cand["price"])
        tp1_source = f"{tp1_cand['source']} @ {tp1_cand['raw_level']} (bar #{tp1_cand['bar_index']})"
    elif use_h1_swing_geometry:
        fb = SWING_TP1_FALLBACK_R * sl_dist + max(0.0, float(spread_price))
        tp1 = (entry + fb) if is_buy else (entry - fb)
        tp1_source = f"SWING_{SWING_TP1_FALLBACK_R:g}R_PROJECTION"
    else:
        # No overhead M15 swing exists (e.g., breakout into fresh ATH/ATL): use capped R projection
        default_tp1_dist = min(hard_ceiling_dist * 0.70, (1.40 if mode_u == "SWING" else 1.25) * sl_dist)
        tp1 = (entry + default_tp1_dist) if is_buy else (entry - default_tp1_dist)
        tp1_source = "M15_NO_OVERHEAD_SWING_FALLBACK"

    if tp2_cand is not None and tp2_cand is not tp1_cand:
        tp2 = float(tp2_cand["price"])
        tp2_source = f"{tp2_cand['source']} @ {tp2_cand['raw_level']} (bar #{tp2_cand['bar_index']})"
    else:
        default_tp2_dist = min(hard_ceiling_dist, (SWING_TP2_FALLBACK_R if use_h1_swing_geometry else 2.20 if mode_u == "SWING" else 1.90) * sl_dist)
        tp2 = (entry + default_tp2_dist) if is_buy else (entry - default_tp2_dist)
        tp2_source = "M15_CAPPED_EXTENSION_FALLBACK"

    # Enforce Hard Ceiling Clamp on TP2 and TP1
    if hard_ceiling_dist > 0 and abs(tp2 - entry) > hard_ceiling_dist:
        was_clamped = True
        limiting_cap = min(caps_map.items(), key=lambda kv: kv[1])[0] if caps_map else "HARD_CEILING"
        caps_applied.append(f"TP2_CLAMPED_BY_{limiting_cap} ({hard_ceiling_dist})")
        within_cap = [c for c in m15_candidates if c["distance"] <= hard_ceiling_dist and c["distance"] >= abs(tp1 - entry)]
        if within_cap:
            tp2 = float(within_cap[-1]["price"])
            tp2_source = f"{within_cap[-1]['source']} @ {within_cap[-1]['raw_level']} (capped)"
        else:
            tp2 = (entry + hard_ceiling_dist) if is_buy else (entry - hard_ceiling_dist)
            tp2_source = f"CAPPED_{limiting_cap}"

    if hard_ceiling_dist > 0 and abs(tp1 - entry) > hard_ceiling_dist:
        was_clamped = True
        caps_applied.append(f"TP1_CLAMPED_TO_70PCT_CEILING ({round(hard_ceiling_dist * 0.70, digits)})")
        tp1 = (entry + hard_ceiling_dist * 0.70) if is_buy else (entry - hard_ceiling_dist * 0.70)
        tp1_source = f"CAPPED_70PCT_CEILING (was {tp1_source})"

    if is_buy and tp2 < tp1:
        tp2 = tp1
    elif (not is_buy) and tp2 > tp1:
        tp2 = tp1

    # 6. Validate Minimum Net R:R for TP1
    net_tp1_dist = abs(tp1 - entry) - max(0.0, float(spread_price))
    tp1_rr = round(net_tp1_dist / sl_dist, 2) if sl_dist > 0 else 0.0
    tp2_rr = round((abs(tp2 - entry) - max(0.0, float(spread_price))) / sl_dist, 2) if sl_dist > 0 else 0.0
    valid_target = tp1_rr >= (eff_min_rr - 1e-4)
    rejection_reason = None if valid_target else (
        f"NO_VALID_{'H1' if use_h1_swing_geometry else 'M15'}_TARGET: Nearest TP1 ({round(tp1, digits)}) gives {tp1_rr:.2f}R < min_rr {eff_min_rr:.2f}R"
    )

    # 7. M15 Dealing Range % (0 = range low, 100 = range high)
    dealing_range_pct = 50.0
    range_df = m15_bars if (m15_bars is not None and len(m15_bars) >= 15) else h1_bars
    if range_df is not None and len(range_df) >= 10:
        r_high = float(range_df["high"].tail(40).max())
        r_low = float(range_df["low"].tail(40).min())
        if r_high > r_low:
            dealing_range_pct = round(max(0.0, min(100.0, ((entry - r_low) / (r_high - r_low)) * 100.0)), 1)

    r_sl = round(candidate_sl, digits)
    r_tp1 = round(tp1, digits)
    r_tp2 = round(tp2, digits)

    return {
        "valid_target": valid_target,
        "rejection_reason": rejection_reason,
        "structure_tf": "H1" if use_h1_swing_geometry else "M15",
        "mode": mode_u,
        "direction": dir_u,
        "candidate_sl": r_sl,
        "sl_source": sl_source,
        "sl_mode": sl_mode_u,
        "candidate_tp1": r_tp1,
        "tp1_source": tp1_source,
        "candidate_tp2": r_tp2,
        "tp2_source": tp2_source,
        # Backward-compatible aliases (now strictly M15-anchored, zero H4/D1 air targets)
        "candidate_tp1_nearest_h1": r_tp1,
        "candidate_tp2_nearest_h4": r_tp2,
        "tp1_rr": tp1_rr,
        "tp2_rr": tp2_rr,
        "min_rr_required": eff_min_rr,
        "candidate_levels": m15_candidates[:8],
        "tp1_skipped_levels": tp1_skipped_levels,
        "h1_atr_14": round(h1_atr, digits),
        "caps_evaluated": caps_map,
        "caps_applied": caps_applied,
        "adr_14": round(adr_14, digits),
        "adr_used_pct": round(adr_used_pct, 1),
        "room_to_swing": round(abs(r_tp2 - entry), digits),
        "dealing_range_pct": dealing_range_pct,
        "m15_atr_14": round(m15_atr, digits),
        "trigger_atr": round(m15_atr, digits),
        "hard_ceiling_dist": round(hard_ceiling_dist, digits),
        "was_adr_clamped": was_clamped,
    }
