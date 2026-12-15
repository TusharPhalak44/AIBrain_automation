"""Counterfactual Shadow Simulator for Blocked Setups (AIBrain V4 Phase 3.2).

For every setup blocked by a learned rule, gate, or arbiter (`TradeFeature.status == 'BLOCKED'`),
simulates what would have happened using subsequent closed M1/M5/M15 bars with the EXACT SAME
exit mechanics as `PositionManager` / `StrategyBacktester` (`simulate_position_manager_bar_step`)
and XM Global friction (`xm_fee_engine.calculate_trade_friction`: spread, slippage, swap).

Persists `would_have_r`, `would_have_exit_reason`, and `counterfactual_resolved_at_utc`.
Idempotent and resumable.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
from typing import Any, Callable, Dict, Optional
import pandas as pd
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import TradeFeature
from backend.app.strategy_lab.backtester import simulate_position_manager_bar_step
from backend.app.strategy_lab.ohlcv_cache import TF_MINUTES, load_ohlcv_cache
from backend.app.strategy_lab.xm_fee_model import xm_fee_engine

logger = logging.getLogger(__name__)


def _to_utc(dt_val: Any) -> datetime:
    if isinstance(dt_val, datetime):
        return dt_val if dt_val.tzinfo else dt_val.replace(tzinfo=timezone.utc)
    ts = pd.to_datetime(dt_val, utc=True)
    return ts.to_pydatetime()


def simulate_counterfactual_trade(
    *,
    symbol: str,
    mode: str,
    direction: str,
    entry_price: float,
    sl: float,
    tp1: float,
    tp2: float,
    entry_time_utc: datetime,
    future_bars_df: pd.DataFrame,
    m15_history_df: Optional[pd.DataFrame] = None,
    lots: float = 0.10,
    slippage_points: Optional[int] = None,
    commission_per_lot: float = 0.0,
) -> Dict[str, Any]:
    """
    Simulate a single blocked setup forward over `future_bars_df` using the exact
    `simulate_position_manager_bar_step` + `xm_fee_engine.calculate_trade_friction` parity path.

    Returns dict with `resolved`, `would_have_r`, `would_have_exit_reason`, `net_pnl`, `bars_simulated`.
    """
    dir_u = (direction or "BUY").upper()
    mode_u = (mode or "SCALP").upper()
    init_risk = abs(entry_price - sl)
    if entry_price <= 0 or sl <= 0 or tp1 <= 0 or tp2 <= 0 or init_risk <= 1e-9:
        return {
            "resolved": False,
            "would_have_r": 0.0,
            "would_have_exit_reason": "INVALID_GEOMETRY",
            "net_pnl": 0.0,
            "bars_simulated": 0,
        }
    if future_bars_df is None or future_bars_df.empty:
        return {
            "resolved": False,
            "would_have_r": None,
            "would_have_exit_reason": "NO_FUTURE_BARS",
            "net_pnl": 0.0,
            "bars_simulated": 0,
        }

    df = future_bars_df.copy()
    df["time"] = pd.to_datetime(df["time"], utc=True)
    entry_ts = _to_utc(entry_time_utc)
    df = df[df["time"] >= pd.Timestamp(entry_ts)].sort_values("time").reset_index(drop=True)
    if df.empty:
        return {
            "resolved": False,
            "would_have_r": None,
            "would_have_exit_reason": "NO_FUTURE_BARS",
            "net_pnl": 0.0,
            "bars_simulated": 0,
        }

    spec = xm_fee_engine.get_symbol_spec(symbol)
    open_pos: Dict[str, Any] = {
        "symbol": symbol,
        "direction": dir_u,
        "mode": mode_u,
        "entry_price": float(entry_price),
        "initial_sl": float(sl),
        "sl": float(sl),
        "tp1": float(tp1),
        "tp2": float(tp2),
        "initial_lots": float(lots),
        "lots": float(lots),
        "peak_r": 0.0,
        "mae_r": 0.0,
        "mfe_r": 0.0,
        "partial_done": False,
    }

    # Estimate 1R dollar risk at initial lots for friction-adjusted R accounting
    init_risk_friction = xm_fee_engine.calculate_trade_friction(
        symbol=symbol,
        direction=dir_u,
        lots=float(lots),
        entry_price=float(entry_price),
        exit_price=float(sl),
        entry_time=entry_ts,
        exit_time=entry_ts,
        bar_spread_points=0,
        slippage_points=0,
        commission_per_lot=0.0,
    )
    one_r_usd = max(1e-6, abs(float(init_risk_friction["gross_pnl"])))

    total_net_pnl = 0.0
    exit_reason = "HORIZON_CLOSE"
    bars_sim = 0
    closed = False

    for i in range(len(df)):
        row = df.iloc[i]
        bar_ts = _to_utc(row["time"])
        bar_high = float(row["high"])
        bar_low = float(row["low"])
        bar_close = float(row["close"])
        bar_spread = int(row["spread"]) if "spread" in df.columns and pd.notna(row["spread"]) else spec.default_spread_pts
        bars_sim += 1

        step = simulate_position_manager_bar_step(
            open_pos=open_pos,
            bar_high=bar_high,
            bar_low=bar_low,
            bar_close=bar_close,
            bar_spread_points=bar_spread,
            spec=spec,
            m15_history_df=m15_history_df,
        )

        if step["tp1_partial"] and step["partial_lots"] > 0:
            fr_part = xm_fee_engine.calculate_trade_friction(
                symbol=symbol,
                direction=dir_u,
                lots=float(step["partial_lots"]),
                entry_price=float(entry_price),
                exit_price=float(tp1),
                entry_time=entry_ts,
                exit_time=bar_ts,
                bar_spread_points=bar_spread,
                slippage_points=slippage_points,
                commission_per_lot=commission_per_lot,
            )
            total_net_pnl += float(fr_part["net_pnl"])

        if step["sl_hit"] or step["tp2_hit"]:
            fr_rem = xm_fee_engine.calculate_trade_friction(
                symbol=symbol,
                direction=dir_u,
                lots=float(step["closed_lots"]),
                entry_price=float(entry_price),
                exit_price=float(step["exit_price"]),
                entry_time=entry_ts,
                exit_time=bar_ts,
                bar_spread_points=bar_spread,
                slippage_points=slippage_points,
                commission_per_lot=commission_per_lot,
            )
            total_net_pnl += float(fr_rem["net_pnl"])
            exit_reason = str(step["exit_reason"])
            closed = True
            break

    if not closed and open_pos["lots"] > 0:
        last_row = df.iloc[-1]
        last_ts = _to_utc(last_row["time"])
        last_close = float(last_row["close"])
        last_spread = int(last_row["spread"]) if "spread" in df.columns and pd.notna(last_row["spread"]) else spec.default_spread_pts
        fr_end = xm_fee_engine.calculate_trade_friction(
            symbol=symbol,
            direction=dir_u,
            lots=float(open_pos["lots"]),
            entry_price=float(entry_price),
            exit_price=last_close,
            entry_time=entry_ts,
            exit_time=last_ts,
            bar_spread_points=last_spread,
            slippage_points=slippage_points,
            commission_per_lot=commission_per_lot,
        )
        total_net_pnl += float(fr_end["net_pnl"])
        exit_reason = "HORIZON_CLOSE"

    would_have_r = round(total_net_pnl / one_r_usd, 4)
    return {
        "resolved": True,
        "would_have_r": would_have_r,
        "would_have_exit_reason": exit_reason,
        "net_pnl": round(total_net_pnl, 2),
        "bars_simulated": bars_sim,
    }


def _default_bars_provider(symbol: str, start_utc: datetime, end_utc: datetime) -> Optional[pd.DataFrame]:
    """Load real cached XM Global bars (prefer M1 -> M5 -> M15 -> H1; never synthetic)."""
    d_from = start_utc.isoformat()
    d_to = end_utc.isoformat()
    for tf in ("M1", "M5", "M15", "H1"):
        df = load_ohlcv_cache(symbol, tf, date_from=d_from, date_to=d_to)
        if df is None or df.empty:
            continue
        # Require the cache to really cover the whole horizon; a truncated window would be resolved as an early
        # HORIZON_CLOSE and silently bias would_have_r. Fall through to a coarser timeframe instead.
        tol = pd.Timedelta(minutes=2 * TF_MINUTES.get(tf, 60))
        first_t = pd.to_datetime(df["time"].iloc[0], utc=True)
        last_t = pd.to_datetime(df["time"].iloc[-1], utc=True)
        if first_t <= pd.Timestamp(start_utc) + tol and last_t >= pd.Timestamp(end_utc) - tol:
            return df
    return None


def resolve_pending_counterfactuals(
    db: Session,
    *,
    bars_provider: Optional[Callable[[str, datetime, datetime], Optional[pd.DataFrame]]] = None,
    horizon_minutes_scalp: int = 180,
    horizon_minutes_swing: int = 1440,
    max_rows: int = 200,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Idempotent & resumable background job:
    Resolves `would_have_r` for blocked `TradeFeature` rows whose horizon has elapsed.
    """
    now = now_dt or now_utc()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    provider = bars_provider or _default_bars_provider
    pending = (
        db.query(TradeFeature)
        .filter(
            TradeFeature.status == "BLOCKED",
            TradeFeature.would_have_r.is_(None),
        )
        .order_by(TradeFeature.entry_time_utc.asc())
        .limit(max_rows)
        .all()
    )

    resolved_count = 0
    skipped_horizon = 0
    skipped_no_bars = 0

    for row in pending:
        entry_dt = _to_utc(row.entry_time_utc)
        horizon_min = horizon_minutes_scalp if (row.mode or "").upper() == "SCALP" else horizon_minutes_swing
        horizon_end = entry_dt + timedelta(minutes=horizon_min)
        if now < horizon_end:
            skipped_horizon += 1
            continue

        bars_df = provider(row.symbol, entry_dt, horizon_end)
        if bars_df is None or bars_df.empty:
            skipped_no_bars += 1
            continue

        sim = simulate_counterfactual_trade(
            symbol=row.symbol,
            mode=row.mode,
            direction=row.direction,
            entry_price=float(row.entry_price or 0.0),
            sl=float(row.sl or 0.0),
            tp1=float(row.tp1 or 0.0),
            tp2=float(row.tp2 or 0.0),
            entry_time_utc=entry_dt,
            future_bars_df=bars_df,
        )
        if sim["resolved"] and sim["would_have_r"] is not None:
            row.would_have_r = Decimal(str(round(float(sim["would_have_r"]), 4)))
            row.would_have_exit_reason = str(sim["would_have_exit_reason"])[:48]
            row.counterfactual_resolved_at_utc = now
            resolved_count += 1

    if resolved_count > 0:
        db.commit()

    return {
        "checked": len(pending),
        "resolved": resolved_count,
        "skipped_horizon_not_elapsed": skipped_horizon,
        "skipped_no_bars": skipped_no_bars,
    }
