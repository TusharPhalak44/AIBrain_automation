"""Single Leak-Free Shared Feature Pipeline (AIBrain V5 Module A / Phase 2).

One canonical function `compute_features(bars_by_tf, as_of_time, ...)` shared by:
  - Live trading (`market_packet.py`)
  - Backtesting & Strategy Factory (`backtester.py`)
  - Feature store & learning loop (`learning/feature_store.py`)

HARD LOOK-AHEAD INVARIANT (Plan Section 1.7 & 3.5):
  Every bar is left-labeled by its open timestamp `t_open`. A bar on timeframe `tf`
  closes at `t_close = t_open + TF_DURATION[tf]`. `slice_closed_bars_as_of()` keeps
  STRICTLY bars with `t_close <= as_of_time`. Any forming bar or future bar is invisible.
  Therefore `compute_features(bars_truncated_at_T, T)` is guaranteed bit-for-bit identical
  to `compute_features(full_bars_with_future_data, T)`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
import numpy as np
import pandas as pd

from backend.app.ai_brain.news_guard import news_guard
from backend.app.ai_brain.swing_structure_engine import compute_htf_bias_consensus
from backend.app.core.instruments import get_point_size, get_symbol_spec, infer_session_tag
from backend.app.strategy_lab.indicators import (
    atr,
    detect_fvg,
    detect_liquidity_sweep,
    ema,
    rsi,
    swing_highs,
    swing_lows,
)
from backend.app.strategy_lab.ohlcv_cache import TF_MINUTES


def _to_utc_ts(val: Any) -> pd.Timestamp:
    ts = pd.Timestamp(val)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def slice_closed_bars_as_of(
    df: Optional[pd.DataFrame],
    timeframe: str,
    as_of_time: Any,
) -> pd.DataFrame:
    """Return ONLY bars strictly closed at or before `as_of_time` (`bar_open + tf_duration <= as_of_time`)."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return pd.DataFrame(columns=["time_utc", "open", "high", "low", "close", "tick_volume", "spread_points"])

    time_col = "time_utc" if "time_utc" in df.columns else ("time" if "time" in df.columns else None)
    if time_col is None:
        return pd.DataFrame(columns=["time_utc", "open", "high", "low", "close", "tick_volume", "spread_points"])

    tf_u = timeframe.strip().upper()
    tf_mins = TF_MINUTES.get(tf_u, 15)
    cutoff_open = _to_utc_ts(as_of_time) - pd.Timedelta(minutes=tf_mins)

    times = pd.to_datetime(df[time_col], utc=True, errors="coerce")
    mask = times.notna() & (times <= cutoff_open)
    sliced = df.loc[mask].copy()
    if sliced.empty:
        return sliced.reset_index(drop=True)

    sliced["_t_sort"] = times.loc[mask]
    sliced = sliced.sort_values("_t_sort").drop(columns=["_t_sort"]).reset_index(drop=True)
    return sliced


def _classify_swing_structure(df: pd.DataFrame) -> str:
    """Classify recent closed swing structure as HH_HL, LH_LL, RANGING, or MIXED."""
    if df is None or len(df) < 15:
        return "RANGING"
    sh = swing_highs(df, left=2, right=2).dropna()
    sl = swing_lows(df, left=2, right=2).dropna()
    if len(sh) < 2 or len(sl) < 2:
        return "RANGING"
    hh = float(sh.iloc[-1]) > float(sh.iloc[-2])
    hl = float(sl.iloc[-1]) > float(sl.iloc[-2])
    lh = float(sh.iloc[-1]) < float(sh.iloc[-2])
    ll = float(sl.iloc[-1]) < float(sl.iloc[-2])
    if hh and hl:
        return "HH_HL"
    if lh and ll:
        return "LH_LL"
    if (hh and ll) or (lh and hl):
        return "MIXED"
    return "RANGING"


def compute_features(
    bars_by_tf: Dict[str, Optional[pd.DataFrame]],
    as_of_time: Any,
    *,
    symbol: str = "GOLD#",
    primary_tf: str = "M15",
    spread_points: Optional[float] = None,
    planned_sl_distance: Optional[float] = None,
    historical_news: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compute the canonical leak-free feature vector strictly from bars closed <= `as_of_time`.

    Plan Section 3.5 required features:
      - ATR(14) per timeframe
      - ADR used %
      - HTF bias consensus
      - EMA slope and distance
      - RSI(14)
      - Swing structure (HH_HL / LH_LL / RANGING / MIXED)
      - Distance to M15 swing high/low
      - FVG presence
      - Liquidity-sweep flag
      - Session tag & day of week
      - Minutes to / after news
      - Spread as % of SL
      - Volatility regime (ATR percentile over 100 bars)
      - Trend or range regime
    """
    as_of_ts = _to_utc_ts(as_of_time)
    as_of_dt = as_of_ts.to_pydatetime()

    # 1. Strictly slice every provided timeframe to closed bars only
    closed: Dict[str, pd.DataFrame] = {}
    for tf_k, raw_df in (bars_by_tf or {}).items():
        if raw_df is None or len(raw_df) == 0:
            continue
        tf_u = str(tf_k).strip().upper()
        sl_df = slice_closed_bars_as_of(raw_df, tf_u, as_of_ts)
        if not sl_df.empty:
            closed[tf_u] = sl_df

    # 2. ATR(14) per available timeframe
    atr_14_by_tf: Dict[str, float] = {}
    for tf_u, df_tf in closed.items():
        if len(df_tf) >= 2:
            a_ser = atr(df_tf, period=14).dropna()
            if len(a_ser) > 0:
                atr_14_by_tf[tf_u] = round(float(a_ser.iloc[-1]), 6)

    p_tf = primary_tf.strip().upper()
    df_primary = closed.get(p_tf)
    if df_primary is None or df_primary.empty:
        # Pick the finest available closed timeframe as primary fallback
        for cand_tf in ("M15", "M5", "H1", "M30", "H4", "M1", "D1"):
            if cand_tf in closed and not closed[cand_tf].empty:
                df_primary = closed[cand_tf]
                p_tf = cand_tf
                break

    df_m15 = closed.get("M15")
    if df_m15 is None or df_m15.empty:
        df_m15 = df_primary

    last_close = float(df_primary["close"].iloc[-1]) if (df_primary is not None and not df_primary.empty) else 0.0
    primary_atr = float(atr_14_by_tf.get(p_tf, 0.0))
    m15_atr_14 = float(atr_14_by_tf.get("M15", primary_atr))

    # 3. ADR(14) & ADR used %
    adr_14 = 0.0
    adr_used_pct = 0.0
    df_d1 = closed.get("D1")
    if df_d1 is not None and len(df_d1) >= 2:
        daily_ranges = (df_d1["high"].astype(float) - df_d1["low"].astype(float)).tail(14)
        adr_14 = round(float(daily_ranges.mean()), 6)
    elif m15_atr_14 > 0:
        adr_14 = round(m15_atr_14 * 8.0, 6)

    if adr_14 > 0 and df_m15 is not None and not df_m15.empty:
        time_col = "time_utc" if "time_utc" in df_m15.columns else "time"
        day_start = as_of_ts.floor("D")
        m15_times = pd.to_datetime(df_m15[time_col], utc=True, errors="coerce")
        today_bars = df_m15.loc[m15_times >= day_start]
        if not today_bars.empty:
            today_rng = float(today_bars["high"].max()) - float(today_bars["low"].min())
            adr_used_pct = round((today_rng / adr_14) * 100.0, 2)

    # 4. HTF bias consensus (H4 / H2 / H1 strictly closed)
    df_h4 = closed.get("H4")
    df_h2 = closed.get("H2")
    df_h1 = closed.get("H1")
    htf_cons_obj = compute_htf_bias_consensus(
        df_h4=df_h4 if (df_h4 is not None and len(df_h4) >= 25) else None,
        df_h2=df_h2 if (df_h2 is not None and len(df_h2) >= 25) else None,
        df_h1=df_h1 if (df_h1 is not None and len(df_h1) >= 25) else None,
        exclude_forming=False,
        symbol=symbol,
    )
    htf_consensus = str(htf_cons_obj.get("consensus", "NEUTRAL"))
    htf_bias = str(htf_cons_obj.get("htf_bias", "NEUTRAL_WAIT"))
    htf_bias_score = 1 if htf_consensus == "BULLISH" else (-1 if htf_consensus == "BEARISH" else 0)

    # 5. EMA(20/50) slope & distance (normalized by ATR) + RSI(14)
    ema_20_val = 0.0
    ema_50_val = 0.0
    ema_20_slope = 0.0
    ema_50_slope = 0.0
    ema_20_dist_atr = 0.0
    ema_50_dist_atr = 0.0
    rsi_14_val = 50.0
    if df_primary is not None and len(df_primary) >= 5:
        closes = df_primary["close"].astype(float)
        e20 = ema(closes, 20)
        e50 = ema(closes, 50)
        ema_20_val = round(float(e20.iloc[-1]), 6)
        ema_50_val = round(float(e50.iloc[-1]), 6)
        look_k = min(5, len(df_primary) - 1)
        denom = max(primary_atr, 1e-9)
        ema_20_slope = round(float(e20.iloc[-1] - e20.iloc[-1 - look_k]) / (look_k * denom), 4)
        ema_50_slope = round(float(e50.iloc[-1] - e50.iloc[-1 - look_k]) / (look_k * denom), 4)
        ema_20_dist_atr = round((last_close - ema_20_val) / denom, 4)
        ema_50_dist_atr = round((last_close - ema_50_val) / denom, 4)
        r_ser = rsi(closes, 14).dropna()
        if len(r_ser) > 0:
            rsi_14_val = round(float(r_ser.iloc[-1]), 2)

    # 6. Swing structure & distance to M15 swing high/low + dealing range %
    swing_structure = _classify_swing_structure(df_m15) if df_m15 is not None else "RANGING"
    m15_sh = 0.0
    m15_sl = 0.0
    dist_sh_atr = 0.0
    dist_sl_atr = 0.0
    dealing_range_pct = 50.0
    if df_m15 is not None and len(df_m15) >= 10:
        sh_ser = swing_highs(df_m15, left=2, right=2).dropna()
        sl_ser = swing_lows(df_m15, left=2, right=2).dropna()
        tail_40 = df_m15.tail(40)
        m15_sh = float(sh_ser.iloc[-1]) if len(sh_ser) > 0 else float(tail_40["high"].max())
        m15_sl = float(sl_ser.iloc[-1]) if len(sl_ser) > 0 else float(tail_40["low"].min())
        denom_m15 = max(m15_atr_14, 1e-9)
        dist_sh_atr = round((m15_sh - last_close) / denom_m15, 4)
        dist_sl_atr = round((last_close - m15_sl) / denom_m15, 4)
        rng_h = float(tail_40["high"].max())
        rng_l = float(tail_40["low"].min())
        if rng_h > rng_l:
            dealing_range_pct = round(((last_close - rng_l) / (rng_h - rng_l)) * 100.0, 2)

    # 7. FVG presence & liquidity-sweep flag (on closed bars only)
    fvg_bullish = False
    fvg_bearish = False
    liquidity_sweep_flag = 0
    if df_primary is not None and len(df_primary) >= 5:
        fvg_df = detect_fvg(df_primary)
        fvg_bullish = bool(fvg_df["fvg_bullish"].tail(3).any())
        fvg_bearish = bool(fvg_df["fvg_bearish"].tail(3).any())
        sw_ser = detect_liquidity_sweep(df_primary, lookback=min(20, max(5, len(df_primary) - 2)))
        last_sw = int(sw_ser.iloc[-1])
        if last_sw == 0 and len(sw_ser) >= 2:
            last_sw = int(sw_ser.iloc[-2])
        liquidity_sweep_flag = last_sw

    # 8. Session tag, day of week, hour UTC
    session_tag = infer_session_tag(as_of_dt)
    day_of_week = int(as_of_dt.weekday())
    hour_utc = int(as_of_dt.hour)

    # 9. Minutes to / after news (reusing news_guard)
    minutes_to_news = 999.0
    minutes_since_news = 999.0
    in_news_blackout = False
    if historical_news is not None:
        affected = news_guard.parse_affected_currencies(symbol)
        if historical_news:
            n_res = news_guard.check_blackout(symbol=symbol, current_time_utc=as_of_dt, custom_events=historical_news)
            in_news_blackout = bool(n_res.is_blackout)
            upcoming_diffs: List[float] = []
            past_diffs: List[float] = []
            for ev in historical_news:
                ev_ccy = str(ev.get("currency", "")).upper()
                ev_imp = str(ev.get("impact", "HIGH")).upper()
                if ev_ccy not in affected or ev_imp != "HIGH":
                    continue
                ev_t = ev.get("event_time_utc")
                if isinstance(ev_t, str):
                    ev_t = pd.to_datetime(ev_t, utc=True).to_pydatetime()
                if isinstance(ev_t, datetime):
                    if ev_t.tzinfo is None:
                        ev_t = ev_t.replace(tzinfo=timezone.utc)
                    diff_m = (ev_t - as_of_dt).total_seconds() / 60.0
                    if diff_m >= 0:
                        upcoming_diffs.append(diff_m)
                    else:
                        past_diffs.append(-diff_m)
            if upcoming_diffs:
                minutes_to_news = round(min(upcoming_diffs), 2)
            if past_diffs:
                minutes_since_news = round(min(past_diffs), 2)
    else:
        try:
            n_res = news_guard.check_blackout(symbol=symbol, current_time_utc=as_of_dt)
            if n_res is not None:
                in_news_blackout = bool(n_res.is_blackout)
                if n_res.minutes_to_release is not None:
                    if n_res.minutes_to_release >= 0:
                        minutes_to_news = round(float(n_res.minutes_to_release), 2)
                    else:
                        minutes_since_news = round(abs(float(n_res.minutes_to_release)), 2)
        except Exception:
            pass

    # 10. Spread as % of SL
    spec = get_symbol_spec(symbol)
    digits = spec.digits if spec else 2
    pt_size = get_point_size(symbol, digits=digits)
    if spread_points is None:
        if df_primary is not None and not df_primary.empty:
            sp_col = "spread_points" if "spread_points" in df_primary.columns else ("spread" if "spread" in df_primary.columns else None)
            if sp_col:
                spread_points = float(df_primary[sp_col].iloc[-1] or 0.0)
        if not spread_points:
            spread_points = float(spec.default_spread_points if spec else 20)
    spread_price = round(float(spread_points) * pt_size, 6)
    eff_sl_dist = float(planned_sl_distance) if (planned_sl_distance and planned_sl_distance > 0) else (1.5 * m15_atr_14)
    spread_pct_of_sl = round((spread_price / eff_sl_dist) * 100.0, 2) if eff_sl_dist > 0 else 0.0

    # 11. Volatility regime (ATR(14) percentile over last 100 closed bars)
    vol_pct = 50.0
    if df_primary is not None and len(df_primary) >= 16:
        atr_series = atr(df_primary, period=14).dropna().tail(100)
        if len(atr_series) >= 5:
            cur_a = float(atr_series.iloc[-1])
            vol_pct = round(float((atr_series <= cur_a).mean()) * 100.0, 2)
    vol_regime = "LOW" if vol_pct < 25.0 else ("HIGH" if vol_pct > 75.0 else "NORMAL")

    # 12. Trend vs Range regime (deterministic from EMA separation, slope, and structure)
    ema_sep_atr = abs(ema_20_val - ema_50_val) / max(primary_atr, 1e-9) if primary_atr > 0 else 0.0
    is_trending = (
        (swing_structure in ("HH_HL", "LH_LL") and ema_sep_atr >= 0.35)
        or (ema_sep_atr >= 0.75 and abs(ema_20_slope) >= 0.05)
    )
    market_regime = "TREND" if is_trending else "RANGE"

    return {
        "as_of_utc": as_of_ts.isoformat(),
        "symbol": spec.symbol if spec else symbol.upper(),
        "primary_tf": p_tf,
        "last_close": round(last_close, 6),
        "atr_14_by_tf": atr_14_by_tf,
        "m15_atr_14": round(m15_atr_14, 6),
        "h1_atr_14": round(float(atr_14_by_tf.get("H1", 0.0)), 6),
        "h4_atr_14": round(float(atr_14_by_tf.get("H4", 0.0)), 6),
        "d1_atr_14": round(float(atr_14_by_tf.get("D1", 0.0)), 6),
        "adr_14": adr_14,
        "adr_used_pct": adr_used_pct,
        "htf_bias_consensus": htf_consensus,
        "htf_bias": htf_bias,
        "htf_bias_score": htf_bias_score,
        "htf_per_tf": htf_cons_obj.get("per_tf", {}),
        "ema_20": ema_20_val,
        "ema_50": ema_50_val,
        "ema_20_slope": ema_20_slope,
        "ema_50_slope": ema_50_slope,
        "ema_20_dist_atr": ema_20_dist_atr,
        "ema_50_dist_atr": ema_50_dist_atr,
        "rsi_14": rsi_14_val,
        "swing_structure": swing_structure,
        "m15_swing_high": round(m15_sh, 6),
        "m15_swing_low": round(m15_sl, 6),
        "dist_to_m15_swing_high_atr": dist_sh_atr,
        "dist_to_m15_swing_low_atr": dist_sl_atr,
        "dealing_range_pct": dealing_range_pct,
        "fvg_bullish": fvg_bullish,
        "fvg_bearish": fvg_bearish,
        "has_fvg": bool(fvg_bullish or fvg_bearish),
        "liquidity_sweep_flag": liquidity_sweep_flag,
        "session_tag": session_tag,
        "day_of_week": day_of_week,
        "hour_utc": hour_utc,
        "minutes_to_news": minutes_to_news,
        "minutes_since_news": minutes_since_news,
        "in_news_blackout": in_news_blackout,
        "spread_points": round(float(spread_points), 2),
        "spread_price": spread_price,
        "spread_pct_of_sl": spread_pct_of_sl,
        "volatility_percentile_100": vol_pct,
        "volatility_regime": vol_regime,
        "market_regime": market_regime,
    }
