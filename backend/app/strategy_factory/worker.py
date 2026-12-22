"""Strictly Isolated Strategy Factory Worker & Multiprocessing Pool (AIBrain V5 Module C / Phase 4).

ISOLATION INVARIANT (Requirement #5, verified by AST test):
  - This module MUST NEVER import `mt5_actor`, `order_executor`, `MetaTrader5`,
    `backend.app.mt5_bridge`, `backend.app.db.session`, or `backend.app.db.models`.
  - Workers receive pure serializable payloads (combination spec dict, bar DataFrame/records,
    Phase 2 cost snapshot dict) and return pure serializable trade lists & equity curves.
  - All backtests use Phase 2 time-of-day spread, commission, swap (incl. Wednesday 3x),
    and market-order slippage = 0.5 * spread; stress tests apply spread_mult=1.5 and
    slippage_mult=2.0 on top of these real costs (Requirement #4).
"""

from __future__ import annotations

from datetime import datetime, timezone
import math
import multiprocessing
import os
from typing import Any, Callable, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

from backend.app.core.instruments import infer_session_tag
from backend.app.execution.exit_profiles import ExitProfileConfig, PositionState, step_exit_profile
from backend.app.execution.strategy_adapters import get_strategy
from backend.app.execution.trade_rules import (
    EntryRuleConfig,
    SLRuleConfig,
    TPRuleConfig,
    build_parameterised_trade_plan,
)
from backend.app.strategy_lab.indicators import atr as calc_atr, ema as calc_ema
from backend.app.strategy_lab.xm_fee_model import XMFeeEngine


_TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H2": 120, "H4": 240, "D1": 1440}


def _to_utc_dt(val: Any) -> datetime:
    if isinstance(val, pd.Timestamp):
        dt = val.to_pydatetime()
    elif isinstance(val, datetime):
        dt = val
    else:
        dt = pd.to_datetime(val, utc=True).to_pydatetime()
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _session_matches(dt_utc: datetime, session_window: str) -> bool:
    sw = (session_window or "ALL").upper()
    if sw in ("ALL", "24/7", "ANY"):
        return True
    tag = infer_session_tag(dt_utc).upper()
    if sw == "ASIA":
        return tag in ("ASIA", "ASIAN", "ASIAN_RANGE")
    if sw == "LONDON":
        return tag in ("LONDON", "LONDON_OPEN", "NY_OVERLAP", "LONDON_NY_OVERLAP")
    if sw == "NY":
        return tag in ("NEW_YORK", "NY", "NY_OVERLAP", "NY_AFTERNOON", "LONDON_NY_OVERLAP")
    if sw == "LONDON_NY_OVERLAP":
        return tag in ("LONDON_NY_OVERLAP", "NY_OVERLAP")
    # Custom HH:MM-HH:MM UTC window
    if "-" in sw and ":" in sw:
        try:
            s_part, e_part = sw.split("-", 1)
            sh, sm = [int(x) for x in s_part.split(":")]
            eh, em = [int(x) for x in e_part.split(":")]
            cur_min = dt_utc.hour * 60 + dt_utc.minute
            start_min = sh * 60 + sm
            end_min = eh * 60 + em
            if start_min <= end_min:
                return start_min <= cur_min <= end_min
            return cur_min >= start_min or cur_min <= end_min
        except Exception:
            return True
    return True


def _resolve_real_tod_spread(
    hour_utc: int,
    bar_spread_points: int,
    cost_snapshot: Dict[str, Any],
    default_spread_pts: int,
) -> float:
    """Resolve Phase 2 time-of-day spread points for `hour_utc`."""
    tod_map = cost_snapshot.get("tod_spread_by_hour") or {}
    # Keys may be int or str after JSON/pickle round-trip
    val = tod_map.get(hour_utc)
    if val is None:
        val = tod_map.get(str(hour_utc))
    if val is not None and float(val) > 0:
        return float(val)
    if bar_spread_points and bar_spread_points > 0:
        return float(bar_spread_points)
    return float(cost_snapshot.get("fallback_spread_points") or default_spread_pts or 20.0)


def _precompute_htf_bias_array(
    bars_times_ns: np.ndarray,
    tf_minutes: int,
    htf_dfs: Dict[str, pd.DataFrame],
    htf_filter: str,
) -> List[str]:
    """Precompute strictly closed-bar HTF trend bias for every bar index in O(N log M) (zero look-ahead)."""
    n = len(bars_times_ns)
    hf = (htf_filter or "NONE").upper()
    if hf == "NONE" or not htf_dfs:
        return ["NEUTRAL"] * n

    tfs = ["H1"] if hf == "H1" else (["H4"] if hf == "H4" else ["H1", "H4"])
    decision_ns = bars_times_ns + np.int64(tf_minutes * 60) * np.int64(1_000_000_000)

    per_tf_votes: List[List[str]] = []
    for tf in tfs:
        df_tf = htf_dfs.get(tf)
        if df_tf is None or len(df_tf) < 25:
            continue
        mins = _TF_MINUTES.get(tf, 60)
        tf_times = pd.to_datetime(df_tf["time"], utc=True)
        # Convert to UTC epoch nanoseconds reliably across pandas 2/3
        tf_open_ns = tf_times.astype("int64").to_numpy()
        # Handle microsecond vs nanosecond datetime resolution in pandas 3
        if tf_open_ns[-1] < 10**17:
            tf_open_ns = tf_open_ns * np.int64(1000)
        tf_close_ns = tf_open_ns + np.int64(mins * 60) * np.int64(1_000_000_000)

        closes = df_tf["close"].astype(float)
        ef = calc_ema(closes, 20).to_numpy(dtype=float)
        es = calc_ema(closes, 50).to_numpy(dtype=float)

        idxs = np.searchsorted(tf_close_ns, decision_ns, side="right") - 1
        tf_votes: List[str] = []
        for idx in idxs:
            if idx < 24:
                tf_votes.append("NEUTRAL")
            elif ef[idx] > es[idx]:
                tf_votes.append("BULLISH")
            elif ef[idx] < es[idx]:
                tf_votes.append("BEARISH")
            else:
                tf_votes.append("NEUTRAL")
        per_tf_votes.append(tf_votes)

    if not per_tf_votes:
        return ["NEUTRAL"] * n

    out: List[str] = []
    for i in range(n):
        vs = [v[i] for v in per_tf_votes if v[i] != "NEUTRAL"]
        if not vs:
            out.append("NEUTRAL")
        elif all(x == "BULLISH" for x in vs):
            out.append("BULLISH")
        elif all(x == "BEARISH" for x in vs):
            out.append("BEARISH")
        else:
            out.append("NEUTRAL")
    return out


def evaluate_combination_window(
    *,
    combo_dict: Dict[str, Any],
    df: pd.DataFrame,
    htf_dfs: Optional[Dict[str, pd.DataFrame]] = None,
    cost_snapshot: Optional[Dict[str, Any]] = None,
    eval_start_utc: Optional[datetime] = None,
    spread_mult: float = 1.0,
    slippage_mult: float = 1.0,
    initial_equity: float = 10000.0,
    risk_pct: float = 0.5,
    custom_strategy: Optional[Any] = None,
    news_events: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deterministic zero-look-ahead bar-by-bar simulation for one CombinationSpec on one window.

    Uses:
      - Shared Module B Strategy Protocol, parameterised Entry/SL/TP rules, and `step_exit_profile`.
      - Phase 2 time-of-day spread, commission, swap (incl. Wed 3x), and 0.5x-spread market slippage.
      - Stress multipliers (`spread_mult=1.5, slippage_mult=2.0`) layered cleanly on top of real costs.
    """
    fee_engine = XMFeeEngine(session=None)
    symbol = str(combo_dict["symbol"]).upper()
    signal_tf = str(combo_dict.get("signal_tf", "M15")).upper()
    spec = fee_engine.get_symbol_spec(symbol)
    c_snap = cost_snapshot or {}

    # Apply real Phase 2 symbol cost overrides (commission & swap) if provided
    commission_per_lot = float(c_snap.get("commission_per_lot_usd", getattr(spec, "commission_per_lot", 0.0)))
    if "swap_long" in c_snap:
        spec.swap_long = float(c_snap["swap_long"])
    if "swap_short" in c_snap:
        spec.swap_short = float(c_snap["swap_short"])
    if "three_day_swap_day" in c_snap:
        spec.three_day_swap_day = int(c_snap["three_day_swap_day"])

    strategy = custom_strategy if custom_strategy is not None else get_strategy(str(combo_dict["strategy_id"]))
    strat_params = dict(combo_dict.get("strategy_params") or {})
    htf_filter = str(combo_dict.get("htf_filter", "NONE")).upper()
    session_window = str(combo_dict.get("session_window", "ALL")).upper()
    days_allowed = set(int(d) for d in (combo_dict.get("days_of_week") or [0, 1, 2, 3, 4, 5, 6]))
    news_cfg = combo_dict.get("news_filter") or {"enabled": True, "minutes": 15}
    news_enabled = bool(news_cfg.get("enabled", True))
    news_window_min = int(news_cfg.get("minutes", 15))
    regime_cfg = combo_dict.get("regime_filter") or {"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0}

    entry_cfg = EntryRuleConfig(**{k: v for k, v in (combo_dict.get("entry_rule") or {}).items() if k in EntryRuleConfig.__dataclass_fields__})
    sl_cfg = SLRuleConfig(**{k: v for k, v in (combo_dict.get("sl_rule") or {}).items() if k in SLRuleConfig.__dataclass_fields__})
    tp_cfg = TPRuleConfig(**{k: v for k, v in (combo_dict.get("tp_rule") or {}).items() if k in TPRuleConfig.__dataclass_fields__})
    exit_cfg = ExitProfileConfig.from_dict(combo_dict.get("exit_profile") or {})

    bars_df = df.copy().reset_index(drop=True)
    bars_df["time"] = pd.to_datetime(bars_df["time"], utc=True)
    n_bars = len(bars_df)
    if n_bars < 30:
        return {"trades": [], "equity_curve": [], "worker_pid": os.getpid(), "bars_evaluated": 0}

    # Precompute strictly causal (index <= i) rolling indicators & arrays once for speed
    atr_series = calc_atr(bars_df, 14).bfill().fillna(0.0).to_numpy(dtype=float)
    ema_fast_s = calc_ema(bars_df["close"].astype(float), 20).to_numpy(dtype=float)
    ema_slow_s = calc_ema(bars_df["close"].astype(float), 50).to_numpy(dtype=float)
    # 100-bar rolling ATR percentile (strictly causal, raw numpy fast path)
    atr_pd = pd.Series(atr_series)
    atr_pct_arr = (
        atr_pd.rolling(100, min_periods=10)
        .apply(lambda w: float(np.mean(w <= w[-1]) * 100.0), raw=True)
        .fillna(50.0)
        .to_numpy(dtype=float)
    )

    tf_minutes = _TF_MINUTES.get(signal_tf, 15)
    htf_views = dict(htf_dfs or {})
    htf_views.setdefault(signal_tf, bars_df)

    # Extract NumPy arrays / Python datetimes once (avoids per-bar pandas iloc Series overhead)
    opens_arr = bars_df["open"].to_numpy(dtype=float)
    highs_arr = bars_df["high"].to_numpy(dtype=float)
    lows_arr = bars_df["low"].to_numpy(dtype=float)
    closes_arr = bars_df["close"].to_numpy(dtype=float)
    spreads_arr = (
        bars_df["spread"].fillna(0).to_numpy(dtype=int)
        if "spread" in bars_df.columns
        else np.zeros(n_bars, dtype=int)
    )
    times_pd = bars_df["time"]
    times_ns = times_pd.astype("int64").to_numpy()
    if times_ns[-1] < 10**17:
        times_ns = times_ns * np.int64(1000)
    bar_dts: List[datetime] = [_to_utc_dt(t) for t in times_pd]
    htf_bias_arr = _precompute_htf_bias_array(times_ns, tf_minutes, htf_views, htf_filter)

    # Pre-parse news timestamps if present
    news_times: List[datetime] = []
    if news_enabled and news_events:
        for ev in news_events:
            try:
                news_times.append(_to_utc_dt(ev["event_time_utc"]))
            except Exception:
                continue

    eval_start_dt = _to_utc_dt(eval_start_utc) if eval_start_utc is not None else None

    equity = float(initial_equity)
    cum_r = 0.0
    trades: List[Dict[str, Any]] = []
    n_plan_signals = 0
    plan_rejects: Dict[str, int] = {}
    equity_curve: List[Dict[str, Any]] = []
    open_state: Optional[PositionState] = None
    open_meta: Dict[str, Any] = {}
    pending_plan: Optional[Dict[str, Any]] = None
    pending_age: int = 0

    lookback_win = max(
        65,
        int(strat_params.get("slow_ema", 50)) + 15,
        int(getattr(strategy, "min_bars", 0) or 0),
    )
    warmup_start = 25

    for i in range(warmup_start, n_bars):
        bar_dt = bar_dts[i]
        bar_open = float(opens_arr[i])
        bar_high = float(highs_arr[i])
        bar_low = float(lows_arr[i])
        bar_close = float(closes_arr[i])
        raw_spread = int(spreads_arr[i])

        # Real Phase 2 time-of-day spread + stress multiplier
        base_spread_pts = _resolve_real_tod_spread(bar_dt.hour, raw_spread, c_snap, spec.default_spread_pts)
        eff_spread_pts = max(1.0, base_spread_pts * float(spread_mult))
        # Market order slippage = 0.5 * spread (Plan Section 5.2), scaled by stress slippage_mult
        eff_slippage_pts = max(0.0, 0.5 * base_spread_pts * float(slippage_mult))
        spread_price = eff_spread_pts * spec.tick_size

        in_eval_window = (eval_start_dt is None) or (bar_dt >= eval_start_dt)

        # 1. Fill pending order from bar i-1 strictly on bar i (zero look-ahead)
        if open_state is None and pending_plan is not None:
            e_type = pending_plan["entry_type"]
            fill_price: Optional[float] = None
            if e_type == "MARKET":
                fill_price = bar_open
            elif e_type == "LIMIT":
                lim_p = float(pending_plan["entry_price"])
                if bar_low <= lim_p <= bar_high:
                    fill_price = lim_p
            elif e_type == "STOP":
                stp_p = float(pending_plan["entry_price"])
                if pending_plan["direction"] == "BUY" and bar_high >= stp_p:
                    fill_price = max(bar_open, stp_p)
                elif pending_plan["direction"] == "SELL" and bar_low <= stp_p:
                    fill_price = min(bar_open, stp_p)

            if fill_price is not None and in_eval_window:
                p_dir = pending_plan["direction"]
                is_buy = p_dir == "BUY"
                # Re-anchor SL/TP distances cleanly if MARKET filled at bar_open
                sl_dist = abs(float(pending_plan["entry_price"]) - float(pending_plan["sl"]))
                tp1_dist = abs(float(pending_plan["tp1"]) - float(pending_plan["entry_price"]))
                tp2_dist = abs(float(pending_plan["tp2"]) - float(pending_plan["entry_price"]))
                eff_sl = round((fill_price - sl_dist) if is_buy else (fill_price + sl_dist), spec.digits)
                eff_tp1 = round((fill_price + tp1_dist) if is_buy else (fill_price - tp1_dist), spec.digits)
                eff_tp2 = round((fill_price + tp2_dist) if is_buy else (fill_price - tp2_dist), spec.digits)
                eff_targets = [
                    round(fill_price + (float(t) - float(pending_plan["entry_price"])), spec.digits)
                    for t in (pending_plan.get("targets") or [])
                ]

                # Position sizing: risk_pct of equity
                risk_usd = max(1.0, equity * (float(risk_pct) / 100.0))
                val_per_lot = (sl_dist / spec.tick_size) * spec.tick_value if spec.tick_size > 0 else 100.0
                raw_lots = risk_usd / max(1e-9, val_per_lot)
                lots = max(spec.volume_min, round(math.floor(raw_lots / spec.volume_step) * spec.volume_step, 4))

                open_state = PositionState(
                    direction=p_dir,
                    entry_price=round(fill_price, spec.digits),
                    initial_sl=eff_sl,
                    current_sl=eff_sl,
                    tp1=eff_tp1,
                    tp2=eff_tp2,
                    lots=lots,
                    initial_lots=lots,
                    highest_high=fill_price,
                    lowest_low=fill_price,
                    parabolic_af=exit_cfg.parabolic_step,
                    parabolic_sar=eff_sl,
                    opened_at_utc=bar_dt,
                    symbol=symbol,
                    mode=pending_plan.get("mode", "SCALP"),
                    is_24_7=(spec.asset_class.upper() == "CRYPTO"),
                    targets=eff_targets,
                )
                open_meta = {
                    "entry_time": bar_dt,
                    "entry_spread_pts": eff_spread_pts,
                    "entry_slippage_pts": eff_slippage_pts if e_type == "MARKET" else 0.0,
                    "partial_net_pnl": 0.0,
                    "partial_gross_pnl": 0.0,
                    "partial_spread_cost": 0.0,
                    "partial_slippage_cost": 0.0,
                    "partial_commission": 0.0,
                    "partial_swap_cost": 0.0,
                    "partial_r_weighted": 0.0,
                    "partial_lots_closed": 0.0,
                }
                pending_plan = None
                pending_age = 0
            else:
                pending_age += 1
                if e_type == "MARKET" or pending_age >= int(pending_plan.get("limit_ttl_bars", 12)):
                    pending_plan = None
                    pending_age = 0

        # 2. Manage active position using shared Module B `step_exit_profile()`
        if open_state is not None:
            hist_slice = bars_df.iloc[max(0, i - 60) : i]
            step = step_exit_profile(
                state=open_state,
                bar={"high": bar_high, "low": bar_low, "close": bar_close},
                bars_history=hist_slice if len(hist_slice) >= 20 else None,
                params=exit_cfg,
                spread_price=spread_price,
                digits=spec.digits,
                volume_min=spec.volume_min,
                volume_step=spec.volume_step,
                bar_time_utc=bar_dt,
            )
            init_risk = abs(open_state.entry_price - open_state.initial_sl)
            init_lots = max(1e-6, open_state.initial_lots)

            partial_legs = step.partial_fills or (
                [(step.partial_lots, open_state.tp1)] if step.tp1_partial and step.partial_lots > 0 else []
            )
            for leg_lots, leg_price in partial_legs:
                fric_p = fee_engine.calculate_trade_friction(
                    symbol=symbol,
                    direction=open_state.direction,
                    lots=leg_lots,
                    entry_price=open_state.entry_price,
                    exit_price=leg_price,
                    entry_time=open_meta["entry_time"],
                    exit_time=bar_dt,
                    bar_spread_points=int(round(open_meta["entry_spread_pts"])),
                    slippage_points=int(round(open_meta["entry_slippage_pts"])),
                    commission_per_lot=commission_per_lot,
                    symbol_spec=spec,
                )
                part_slip_cost = (
                    float(open_meta["entry_slippage_pts"]) * spec.tick_value * leg_lots
                    if open_meta["entry_slippage_pts"] > 0
                    else 0.0
                )
                p_net = float(fric_p["net_pnl"])
                p_gross = float(fric_p["gross_pnl"])
                # Compute net R for the partial leg strictly including friction!
                risk_usd_total = (init_risk / spec.tick_size) * spec.tick_value * init_lots if spec.tick_size > 0 else 1.0
                open_meta["partial_net_pnl"] += p_net
                open_meta["partial_gross_pnl"] += p_gross
                open_meta["partial_spread_cost"] += abs(float(fric_p["spread_cost"]))
                open_meta["partial_slippage_cost"] += part_slip_cost
                open_meta["partial_commission"] += abs(float(fric_p["commission"]))
                open_meta["partial_swap_cost"] += abs(float(fric_p["swap_cost"]))
                open_meta["partial_r_weighted"] += p_net / max(1e-9, risk_usd_total)
                open_meta["partial_lots_closed"] += leg_lots
                equity += p_net

            if step.sl_hit or step.tp2_hit or step.time_stop_hit:
                exit_p = float(step.exit_price)
                rem_lots = float(step.closed_lots)
                fric = fee_engine.calculate_trade_friction(
                    symbol=symbol,
                    direction=open_state.direction,
                    lots=rem_lots,
                    entry_price=open_state.entry_price,
                    exit_price=exit_p,
                    entry_time=open_meta["entry_time"],
                    exit_time=bar_dt,
                    bar_spread_points=int(round(open_meta["entry_spread_pts"])),
                    slippage_points=int(round(open_meta["entry_slippage_pts"])),
                    commission_per_lot=commission_per_lot,
                    symbol_spec=spec,
                )
                # Real total net R (after spread + slippage + swap + commission across ALL legs!)
                risk_usd_total = (init_risk / spec.tick_size) * spec.tick_value * init_lots if spec.tick_size > 0 else 1.0
                rem_net = float(fric["net_pnl"])
                total_net = rem_net + open_meta["partial_net_pnl"]
                total_gross = float(fric["gross_pnl"]) + open_meta["partial_gross_pnl"]
                total_spread = abs(float(fric["spread_cost"])) + open_meta["partial_spread_cost"]
                total_comm = abs(float(fric["commission"])) + open_meta["partial_commission"]
                total_swap = abs(float(fric["swap_cost"])) + open_meta["partial_swap_cost"]
                slip_cost = (float(open_meta["entry_slippage_pts"]) * spec.tick_value * rem_lots) + open_meta["partial_slippage_cost"]
                net_r = round(total_net / max(1e-9, risk_usd_total), 4)

                equity += rem_net
                cum_r += net_r
                hold_min = round(max(0.0, (bar_dt - open_meta["entry_time"]).total_seconds() / 60.0), 1)
                trades.append(
                    {
                        "symbol": symbol,
                        "direction": open_state.direction,
                        "entry_time": open_meta["entry_time"].isoformat(),
                        "exit_time": bar_dt.isoformat(),
                        "entry_price": open_state.entry_price,
                        "exit_price": exit_p,
                        "sl": open_state.initial_sl,
                        "tp1": open_state.tp1,
                        "tp2": open_state.tp2,
                        "lots": open_state.initial_lots,
                        "r_multiple": net_r,
                        "gross_pnl": round(total_gross, 4),
                        "spread_cost": round(total_spread, 4),
                        "slippage_cost": round(slip_cost, 4),
                        "commission": round(total_comm, 4),
                        "swap_cost": round(total_swap, 4),
                        "net_pnl": round(total_net, 4),
                        "hold_minutes": hold_min,
                        "exit_reason": step.exit_reason,
                        "mae_r": open_state.mae_r,
                        "mfe_r": open_state.mfe_r,
                        "targets_hit": int(open_state.targets_hit),
                        "targets_total": len(open_state.targets),
                    }
                )
                equity_curve.append(
                    {
                        "time": bar_dt.isoformat(),
                        "equity": round(equity, 2),
                        "cum_r": round(cum_r, 4),
                    }
                )
                open_state = None
                open_meta = {}
            continue

        # 3. Evaluate new entry signals ONLY inside eval window when flat
        if not in_eval_window or pending_plan is not None or i >= n_bars - 1:
            continue

        # Day-of-week & session filters
        if bar_dt.weekday() not in days_allowed:
            continue
        if not _session_matches(bar_dt, session_window):
            continue

        # Historical Tier-1 news blackout filter
        if news_enabled and news_times:
            blocked_news = False
            for nt in news_times:
                if abs((bar_dt - nt).total_seconds()) <= news_window_min * 60.0:
                    blocked_news = True
                    break
            if blocked_news:
                continue

        # Regime & volatility percentile filter (strictly causal at index i)
        vol_pct = float(atr_pct_arr[i])
        if vol_pct < float(regime_cfg.get("vol_pct_min", 0.0)) or vol_pct > float(regime_cfg.get("vol_pct_max", 100.0)):
            continue
        cur_atr = float(atr_series[i])
        ema_gap_atr = abs(float(ema_fast_s[i]) - float(ema_slow_s[i])) / max(1e-9, cur_atr)
        cur_regime = "TREND" if ema_gap_atr >= 0.75 else "RANGE"
        req_regime = str(regime_cfg.get("regime", "ANY")).upper()
        if req_regime == "TRENDING":
            req_regime = "TREND"
        elif req_regime == "RANGING":
            req_regime = "RANGE"
        if req_regime in ("TREND", "RANGE") and cur_regime != req_regime:
            continue

        # Strictly closed bars <= i
        win_start = max(0, i - lookback_win)
        closed_window = bars_df.iloc[win_start : i + 1]
        htf_bias = htf_bias_arr[i]

        features_i = {
            "symbol": symbol,
            "m15_atr_14": cur_atr,
            "atr_14_by_tf": {signal_tf: cur_atr},
            "atr_percentile_100": vol_pct,
            "regime": cur_regime,
            "htf_bias_consensus": htf_bias,
            "session_tag": infer_session_tag(bar_dt),
            "day_of_week": bar_dt.weekday(),
            # Entry filter sees base real ToD spread so cost-stress tests charge 1.5x/2x on the SAME trades
            "spread_points": base_spread_pts,
        }
        sig = strategy.signal(features_i, {signal_tf: closed_window}, strat_params)
        if sig is None:
            continue

        # HTF alignment filter
        if htf_filter != "NONE" and htf_bias != "NEUTRAL":
            if sig.direction.upper() == "BUY" and htf_bias == "BEARISH":
                continue
            if sig.direction.upper() == "SELL" and htf_bias == "BULLISH":
                continue

        plan = build_parameterised_trade_plan(
            signal=sig,
            bars_by_tf={signal_tf: closed_window},
            features=features_i,
            symbol=symbol,
            entry_cfg=entry_cfg,
            sl_cfg=sl_cfg,
            tp_cfg=tp_cfg,
        )
        n_plan_signals += 1
        if not plan.get("valid"):
            cat = plan_reject_category(plan.get("reason"))
            plan_rejects[cat] = plan_rejects.get(cat, 0) + 1
            continue

        pending_plan = plan
        pending_age = 0

    return {
        "trades": trades,
        "equity_curve": equity_curve,
        "worker_pid": os.getpid(),
        "bars_evaluated": max(0, n_bars - warmup_start),
        "plan_signals": n_plan_signals,
        "plan_rejects": plan_rejects,
    }


def plan_reject_category(reason: Any) -> str:
    """Stable category for a refused trade plan, so failures can say why signals never became trades."""
    s = str(reason or "").strip()
    low = s.lower()
    if "spread friction" in low:
        return "SPREAD_FRICTION"
    if "r:r" in low or "rr " in low:
        return "NET_RR_BELOW_MIN"
    head = "".join(ch for ch in s.split("(", 1)[0].split(":", 1)[0] if not ch.isdigit()).strip()
    return (head.upper().replace(" ", "_") or "INVALID_PLAN")[:40]


def dominant_plan_reject(out: Dict[str, Any]) -> Optional[str]:
    """Fail-reason text when most signals were refused at plan stage, else None."""
    total = int(out.get("plan_signals") or 0)
    rejects = dict(out.get("plan_rejects") or {})
    if total <= 0 or not rejects:
        return None
    cat, n = max(rejects.items(), key=lambda kv: kv[1])
    if n * 2 < total:
        return None
    hint = " (spread is too large a share of the stop: stops too tight for this timeframe)" if cat == "SPREAD_FRICTION" else ""
    return f"SIGNALS_DROPPED_{cat} ({n} of {total} signals refused{hint})"


def _worker_task_entrypoint(task: Dict[str, Any]) -> Dict[str, Any]:
    """Top-level picklable entrypoint executed inside a `spawn` multiprocessing worker."""
    res = evaluate_combination_window(
        combo_dict=task["combo_dict"],
        df=task["df"],
        htf_dfs=task.get("htf_dfs"),
        cost_snapshot=task.get("cost_snapshot"),
        eval_start_utc=task.get("eval_start_utc"),
        spread_mult=float(task.get("spread_mult", 1.0)),
        slippage_mult=float(task.get("slippage_mult", 1.0)),
        initial_equity=float(task.get("initial_equity", 10000.0)),
        risk_pct=float(task.get("risk_pct", 0.5)),
        news_events=task.get("news_events"),
    )
    res["job_id"] = task.get("job_id")
    res["combo_hash"] = task.get("combo_hash")
    return res


def run_parallel_evaluations(
    tasks: List[Dict[str, Any]],
    *,
    max_workers: int = 1,
) -> List[Dict[str, Any]]:
    """Run batch of isolated evaluations either via `spawn` multiprocessing Pool or single-worker."""
    if not tasks:
        return []
    workers = max(1, int(max_workers))
    if workers == 1 or len(tasks) == 1:
        return [_worker_task_entrypoint(t) for t in tasks]

    ctx = multiprocessing.get_context("spawn")
    n_procs = min(workers, len(tasks))
    with ctx.Pool(processes=n_procs) as pool:
        return list(pool.map(_worker_task_entrypoint, tasks))


def preflight_1m_signal_check(
    combo_dict: Dict[str, Any],
    dev_df: pd.DataFrame,
    htf_dfs: Optional[Dict[str, pd.DataFrame]] = None,
    *,
    custom_strategy: Optional[Any] = None,
    sample_days: int = 90,
) -> Tuple[bool, Optional[str]]:
    """Fast 1-month sample check before full 3y factory backtest.

    Returns `(True, None)` if the candidate produces >=1 trade on the trailing `sample_days`
    of `dev_df` (development data only; never touches holdout), or `(False, reason)` with a
    concise diagnostic explaining which gate/condition killed all signals.
    """
    if dev_df is None or len(dev_df) < 60:
        return True, None
    time_col = "time" if "time" in dev_df.columns else "timestamp"
    if time_col not in dev_df.columns:
        return True, None

    ts = pd.to_datetime(dev_df[time_col], utc=True)
    last_ts = ts.iloc[-1]
    first_ts = ts.iloc[0]
    span_days = (last_ts - first_ts).total_seconds() / 86400.0
    if span_days < float(sample_days) + 5.0:
        return True, None

    eval_start = last_ts - pd.Timedelta(days=int(sample_days))
    # Include up to 300 warmup bars prior to eval_start
    eval_idx = int(ts.searchsorted(eval_start))
    slice_start = max(0, eval_idx - 300)
    sample_df = dev_df.iloc[slice_start:].reset_index(drop=True)

    res = evaluate_combination_window(
        combo_dict=combo_dict,
        df=sample_df,
        htf_dfs=htf_dfs,
        eval_start_utc=eval_start.to_pydatetime(),
        custom_strategy=custom_strategy,
    )
    if len(res.get("trades") or []) > 0:
        return True, None

    # Diagnose which condition killed every signal on the 1-month sample
    symbol = str(combo_dict["symbol"])
    signal_tf = str(combo_dict.get("signal_tf") or "M15").upper()
    session_window = str(combo_dict.get("session_window") or "ALL").upper()
    htf_filter = str(combo_dict.get("htf_filter") or "NONE").upper()
    days_allowed = set(int(d) for d in (combo_dict.get("day_of_week_filter") or [0, 1, 2, 3, 4]))
    regime_cfg = dict(combo_dict.get("regime_filter") or {})
    strat_params = dict(combo_dict.get("strategy_params") or {})

    strategy = custom_strategy
    if strategy is None:
        strategy = get_strategy(str(combo_dict["strategy_id"]))

    s_ts = pd.to_datetime(sample_df[time_col], utc=True)
    bar_dts = [_to_utc_dt(x) for x in s_ts]
    n_bars = len(sample_df)
    closes = sample_df["close"].astype(float)
    atr_s = calc_atr(sample_df, 14).fillna(0.0).to_numpy(dtype=float)
    ema_fast_s = calc_ema(closes, 20).fillna(closes).to_numpy(dtype=float)
    ema_slow_s = calc_ema(closes, 50).fillna(closes).to_numpy(dtype=float)
    atr_pct_s = pd.Series(atr_s).rolling(100, min_periods=20).rank(pct=True).fillna(0.5).to_numpy(dtype=float) * 100.0
    times_ns = s_ts.astype("int64").to_numpy()
    tf_min = _TF_MINUTES.get(signal_tf, 15)
    htf_bias_arr = _precompute_htf_bias_array(times_ns, tf_min, htf_dfs or {}, htf_filter)
    lookback_win = max(
        65,
        int(strat_params.get("slow_ema", 50)) + 15,
        int(getattr(strategy, "min_bars", 0) or 0) if strategy is not None else 0,
    )

    eval_dt = eval_start.to_pydatetime()
    n_eval = 0
    n_sess = 0
    n_regime = 0
    n_sig = 0
    n_htf = 0

    req_regime = str(regime_cfg.get("regime", "ANY")).upper()
    if req_regime == "TRENDING":
        req_regime = "TREND"
    elif req_regime == "RANGING":
        req_regime = "RANGE"
    vmin = float(regime_cfg.get("vol_pct_min", 0.0))
    vmax = float(regime_cfg.get("vol_pct_max", 100.0))

    entry_cfg = EntryRuleConfig(
        **{k: v for k, v in (combo_dict.get("entry_rule") or {}).items() if k in EntryRuleConfig.__dataclass_fields__}
    )
    sl_cfg = SLRuleConfig(
        **{k: v for k, v in (combo_dict.get("sl_rule") or {}).items() if k in SLRuleConfig.__dataclass_fields__}
    )
    tp_cfg = TPRuleConfig(
        **{k: v for k, v in (combo_dict.get("tp_rule") or {}).items() if k in TPRuleConfig.__dataclass_fields__}
    )
    plan_reject_reason: Optional[str] = None

    for i in range(25, n_bars - 1):
        bdt = bar_dts[i]
        if bdt < eval_dt:
            continue
        n_eval += 1
        if bdt.weekday() not in days_allowed:
            continue
        if not _session_matches(bdt, session_window):
            continue
        n_sess += 1

        vp = float(atr_pct_s[i])
        if vp < vmin or vp > vmax:
            continue
        cur_atr = float(atr_s[i])
        cur_reg = "TREND" if (abs(float(ema_fast_s[i]) - float(ema_slow_s[i])) / max(1e-9, cur_atr)) >= 0.75 else "RANGE"
        if req_regime in ("TREND", "RANGE") and cur_reg != req_regime:
            continue
        n_regime += 1

        if strategy is None:
            continue
        closed_window = sample_df.iloc[max(0, i - lookback_win) : i + 1]
        htf_bias = htf_bias_arr[i]
        feats = {
            "symbol": symbol,
            "m15_atr_14": cur_atr,
            "atr_14_by_tf": {signal_tf: cur_atr},
            "atr_percentile_100": vp,
            "regime": cur_reg,
            "htf_bias_consensus": htf_bias,
            "session_tag": infer_session_tag(bdt),
            "day_of_week": bdt.weekday(),
            "spread_points": 20.0,
        }
        sig = strategy.signal(feats, {signal_tf: closed_window}, strat_params)
        if sig is None:
            continue
        n_sig += 1

        if htf_filter != "NONE" and htf_bias != "NEUTRAL":
            if sig.direction.upper() == "BUY" and htf_bias == "BEARISH":
                continue
            if sig.direction.upper() == "SELL" and htf_bias == "BULLISH":
                continue
        n_htf += 1
        if plan_reject_reason is None:
            pl = build_parameterised_trade_plan(
                signal=sig,
                bars_by_tf={signal_tf: closed_window},
                features=feats,
                symbol=symbol,
                entry_cfg=entry_cfg,
                sl_cfg=sl_cfg,
                tp_cfg=tp_cfg,
            )
            if not pl.get("valid"):
                plan_reject_reason = str(pl.get("reason") or "invalid trade plan")[:90]

    if n_sess == 0:
        reason = f"NO_SIGNALS: session={session_window} matched 0/{n_eval} bars in {sample_days}d"
    elif n_regime == 0:
        reason = f"NO_SIGNALS: regime={req_regime} vol=[{vmin:.0f},{vmax:.0f}] matched 0/{n_sess} bars in {sample_days}d"
    elif n_sig == 0:
        reason = f"NO_SIGNALS: trigger+DSL filters fired 0/{n_regime} bars in {sample_days}d; relax thresholds"
    elif n_htf == 0:
        reason = f"NO_SIGNALS: htf_filter={htf_filter} blocked all {n_sig} signals in {sample_days}d"
    elif plan_reject_reason:
        reason = f"NO_SIGNALS: {n_htf} signals in {sample_days}d rejected ({plan_reject_reason})"
    else:
        reason = f"NO_SIGNALS: {n_htf} signals in {sample_days}d had no valid fill"
    return False, reason

