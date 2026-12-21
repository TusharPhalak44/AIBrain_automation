"""Unified Strategy & Pipeline Replay Backtesting Engine (Phase 3).

Supports:
1. Zero look-ahead bar-by-bar execution (all indicators/gates evaluated strictly on bars <= i,
   entries filled at bar i+1 open).
2. Four Combine Modes:
   - STRATEGY_ONLY: User Python strategy in isolated AST sandbox (legacy & standalone testing).
   - AI_RULES_ONLY: Live deterministic MTF pipeline (H4/H2/H1 consensus -> M15 swing targets ->
     M1/M15 trigger -> session/news/spread/geometry/RR/learned-rules/HTF/Friday-gap gates).
   - STRATEGY_AS_TRIGGER: Strategy fires signal AND live pipeline gates approve or reject it.
   - STRATEGY_AS_FILTER: Live pipeline generates setup; strategy confirms or vetoes direction.
3. Exact Live Exit Parity (PIPELINE_REPLAY / use_position_manager_exits=True):
   Directly calls position_manager.compute_hwm_target_sl(), 70% partial scale-out at TP1
   (+0.75R micro-lot lock), and PositionManager.compute_runner_trail_sl() on closed M15 pivots.
4. Realistic XM Global Fee Model (spread, slippage, overnight swap with Wednesday 3x, commission).
5. Optional Gemini Replay (use_gemini_replay=False by default) with hard call cap + cache
   keyed by (symbol, bar_time, prompt_hash).
6. Walk-Forward 70/30 In-Sample / Out-of-Sample split, overfitting detection, Parameter Sweep,
   and Side-by-Side Combine Mode comparison.
7. Strictly ZERO synthetic/random-walk candles; validates real MT5/cached/CSV OHLCV integrity.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import itertools
import json
import logging
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

from backend.app.core.clock_sync import mt5_epochs_to_utc, now_utc, to_ist_str
from backend.app.core.instruments import (
    check_session_compatibility,
    get_symbol_spec as get_core_spec,
    infer_session_tag as _infer_session_tag,
)
from backend.app.core.risk_engine import risk_engine
from backend.app.ai_brain.gate_chain import GateCapabilities, TradeCandidate, gate_chain
from backend.app.db.models import BacktestRun, MacroNewsEvent
from backend.app.db.session import SessionLocal
from backend.app.mt5_bridge.mt5_actor import mt5_actor
from backend.app.strategy_lab.indicators import atr as calc_atr, swing_highs, swing_lows
from backend.app.strategy_lab.ohlcv_cache import (
    load_ohlcv_cache,
    resample_ohlcv,
    save_ohlcv_cache,
    validate_ohlcv_dataframe,
)
from backend.app.strategy_lab.sandbox import StrategySandbox
from backend.app.strategy_lab.xm_fee_model import XMFeeEngine, xm_fee_engine

logger = logging.getLogger(__name__)

_TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H2": 120, "H4": 240, "D1": 1440}

TIMEFRAME_MAP = {
    "M1": 1,
    "M5": 5,
    "M15": 15,
    "M30": 30,
    "H1": 16385,
    "H2": 16386,
    "H4": 16388,
    "D1": 16408,
}

VALID_COMBINE_MODES = {
    "STRATEGY_ONLY",
    "AI_RULES_ONLY",
    "STRATEGY_AS_TRIGGER",
    "STRATEGY_AS_FILTER",
}


def _to_utc_datetime(val: Any) -> datetime:
    if isinstance(val, pd.Timestamp):
        dt = val.to_pydatetime()
    elif isinstance(val, datetime):
        dt = val
    else:
        dt = pd.to_datetime(val, utc=True).to_pydatetime()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def fetch_mt5_ohlcv(
    symbol: str,
    timeframe: str = "H1",
    count: int = 500,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    use_cache_fallback: bool = True,
) -> Optional[pd.DataFrame]:
    """Fetch real historical OHLCV bars from MT5 (caching locally), falling back to local cache offline."""
    from backend.app.mt5_bridge.connector import mt5_connector

    if not mt5_connector.is_connected:
        try:
            await mt5_connector.connect("DEMO")
        except Exception:
            pass

    fetched_df: Optional[pd.DataFrame] = None
    try:
        import MetaTrader5 as mt5
        from backend.app.core.instruments import resolve_marketwatch_symbol

        tf_val = TIMEFRAME_MAP.get(timeframe.upper(), mt5.TIMEFRAME_H1)
        mw_sym = resolve_marketwatch_symbol(symbol)
        clean_sym = symbol.rstrip("#")
        ordered_candidates: List[str] = []
        for s in (mw_sym, symbol, clean_sym, f"{clean_sym}#"):
            if s not in ordered_candidates:
                ordered_candidates.append(s)

        def _fetch():
            if not mt5.terminal_info():
                return None
            for s in ordered_candidates:
                mt5.symbol_select(s, True)
                rates = mt5.copy_rates_from_pos(s, tf_val, 0, count)
                if rates is not None and len(rates) > 0:
                    df = pd.DataFrame(rates)
                    df["time"] = mt5_epochs_to_utc(df["time"])  # server time -> true UTC
                    return df
            return None

        for _ in range(3):
            df = await mt5_actor.run_quote(_fetch)
            if df is not None and not df.empty:
                fetched_df = df
                break
            await asyncio.sleep(0.3)
    except Exception as e:
        logger.warning(f"Failed to fetch MT5 historical bars for {symbol} ({timeframe}): {e}")

    if fetched_df is not None and not fetched_df.empty:
        try:
            save_ohlcv_cache(symbol, timeframe, fetched_df)
        except Exception as ce:
            logger.debug(f"Cache save note for {symbol} {timeframe}: {ce}")
        try:
            from backend.app.data_layer.bar_store import parquet_bar_store
            parquet_bar_store.save_bars(symbol, timeframe, fetched_df, source="MT5_BROKER")
        except Exception as pe:
            logger.debug(f"Parquet bar store save note for {symbol} {timeframe}: {pe}")
        out = fetched_df
        if date_from:
            out = out[out["time"] >= pd.to_datetime(date_from, utc=True)]
        if date_to:
            out = out[out["time"] <= pd.to_datetime(date_to, utc=True)]
        return out.reset_index(drop=True) if not out.empty else None

    if use_cache_fallback:
        try:
            from backend.app.data_layer.bar_store import parquet_bar_store
            pq_df = parquet_bar_store.load_bars(
                symbol, timeframe, start_utc=date_from, end_utc=date_to, as_ohlcv_compat=True
            )
            if pq_df is not None and not pq_df.empty:
                logger.info(f"Loaded {len(pq_df)} Parquet real {timeframe} bars for {symbol} (MT5 offline).")
                return pq_df.tail(count).reset_index(drop=True) if (not date_from and not date_to) else pq_df
        except Exception as pe:
            logger.debug(f"Parquet load note for {symbol} {timeframe}: {pe}")

        cached = load_ohlcv_cache(symbol, timeframe, date_from=date_from, date_to=date_to)
        if cached is not None and not cached.empty:
            logger.info(f"Loaded {len(cached)} cached real {timeframe} bars for {symbol} (MT5 offline).")
            return cached.tail(count).reset_index(drop=True) if (not date_from and not date_to) else cached

    return None


def simulate_position_manager_bar_step(
    open_pos: Dict[str, Any],
    bar_high: float,
    bar_low: float,
    bar_close: float,
    bar_spread_points: int,
    spec: Any,
    m15_history_df: Optional[pd.DataFrame] = None,
    exit_profile: Optional[Any] = None,
    bar_time_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Exact PositionManager exit parity step for a single closed OHLC bar.
    Delegates verbatim to `backend.app.execution.exit_profiles.step_exit_profile(...)`
    so live PositionManager and PIPELINE_REPLAY backtests run the exact same code with
    zero duplicated logic across all 5 trail modes (NONE, ATR_CHANDELIER, SWING_PIVOT,
    HWM_TIERS, PARABOLIC_STEP).
    """
    from backend.app.execution.exit_profiles import (
        ExitProfileConfig,
        PositionState,
        step_exit_profile,
    )

    cfg = (
        exit_profile
        if isinstance(exit_profile, ExitProfileConfig)
        else ExitProfileConfig.from_dict(exit_profile)
    )
    spread_price = (bar_spread_points if bar_spread_points > 0 else spec.default_spread_pts) * spec.tick_size

    opened_at_dt: Optional[datetime] = None
    raw_entry_time = open_pos.get("entry_time")
    if raw_entry_time is not None:
        try:
            opened_at_dt = _to_utc_datetime(raw_entry_time)
        except Exception:
            opened_at_dt = None

    state = PositionState(
        direction=str(open_pos["direction"]).upper(),
        entry_price=float(open_pos["entry_price"]),
        initial_sl=float(open_pos["initial_sl"]),
        current_sl=float(open_pos["sl"]),
        tp1=float(open_pos.get("tp1", 0.0)),
        tp2=float(open_pos.get("tp2", 0.0)),
        lots=float(open_pos["lots"]),
        initial_lots=float(open_pos.get("initial_lots", open_pos["lots"])),
        peak_r=float(open_pos.get("peak_r", 0.0)),
        mfe_r=float(open_pos.get("mfe_r", 0.0)),
        mae_r=float(open_pos.get("mae_r", 0.0)),
        bars_held=int(open_pos.get("bars_held", 0)),
        highest_high=float(open_pos.get("highest_high", 0.0)),
        lowest_low=float(open_pos.get("lowest_low", 0.0)),
        tp1_hit=bool(open_pos.get("tp1_hit", False)),
        be_locked=bool(open_pos.get("be_locked", False)),
        tier_code=str(open_pos.get("tier_code", "TIER_0")),
        parabolic_af=float(open_pos.get("parabolic_af", 0.0)),
        parabolic_sar=float(open_pos.get("parabolic_sar", 0.0)),
        opened_at_utc=opened_at_dt,
        symbol=str(open_pos.get("symbol", "")),
        mode=str(open_pos.get("mode", "SCALP")),
        is_24_7=(str(getattr(spec, "asset_class", "")).upper() == "CRYPTO"),
    )

    step_res = step_exit_profile(
        state=state,
        bar={"high": float(bar_high), "low": float(bar_low), "close": float(bar_close)},
        bars_history=m15_history_df,
        params=cfg,
        spread_price=spread_price,
        digits=int(spec.digits),
        volume_min=float(spec.volume_min),
        volume_step=float(spec.volume_step),
        bar_time_utc=bar_time_utc,
    )

    # Sync mutated state back onto open_pos dict for subsequent bars
    open_pos["sl"] = state.current_sl
    open_pos["lots"] = state.lots
    open_pos["peak_r"] = state.peak_r
    open_pos["mfe_r"] = state.mfe_r
    open_pos["mae_r"] = state.mae_r
    open_pos["bars_held"] = state.bars_held
    open_pos["highest_high"] = state.highest_high
    open_pos["lowest_low"] = state.lowest_low
    open_pos["tp1_hit"] = state.tp1_hit
    open_pos["be_locked"] = state.be_locked
    open_pos["tier_code"] = state.tier_code
    open_pos["parabolic_af"] = state.parabolic_af
    open_pos["parabolic_sar"] = state.parabolic_sar

    return step_res.to_legacy_dict()


LIVE_BAR_WINDOW = 150  # bars per timeframe the live MarketPacket fetches; replays must not see more history


def _reentry_block(
    trades: List[Dict[str, Any]],
    signal: Dict[str, Any],
    trade_mode: str,
    h1_structure: Optional[Dict[str, Any]],
    now: datetime,
) -> Optional[str]:
    """Gate name that blocks a new entry given the replay's own closed trades, else None (30 min / 4 h cooldown + guard)."""
    if not trades:
        return None
    from backend.app.ai_brain.reentry_guard import evaluate_reentry

    recent: Dict[str, List[Dict[str, Any]]] = {}
    for tr in trades[-20:]:
        recent.setdefault(str(tr["entry_time"]), []).append(tr)  # partials of one position share an entry time
    last = trades[-1]
    cooldown_min = 30 if str(signal.get("mode", trade_mode)).upper() == "SCALP" else 240
    if last["exit_reason"] == "SL_HIT" and now - _to_utc_datetime(last["exit_time"]) < timedelta(minutes=cooldown_min):
        return "COOLDOWN"
    losses = [
        (legs[-1]["direction"], _to_utc_datetime(legs[-1]["exit_time"]))
        for legs in recent.values()
        if sum(float(t["net_pnl"]) for t in legs) < 0
    ]
    ok, _ = evaluate_reentry(losses, str(signal["signal"]), h1_structure, now)
    return None if ok else "REENTRY_GUARD"


class StrategyBacktester:
    """Unified Strategy Sandbox & Live Pipeline Replay Backtesting Engine."""

    def __init__(self, fee_engine: Optional[XMFeeEngine] = None, session=None):
        self.fee_engine = fee_engine or xm_fee_engine
        self._session = session
        # Cache for optional Gemini replay keyed by (symbol, bar_time_iso, prompt_hash)
        self._gemini_replay_cache: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

    def _load_historical_news(self, start_dt: datetime, end_dt: datetime) -> List[Dict[str, Any]]:
        """Load stored MacroNewsEvent records overlapping the backtest window (1 query)."""
        try:
            db = self._session
            close_db = False
            if db is None:
                db = SessionLocal()
                close_db = True
            try:
                rows = (
                    db.query(MacroNewsEvent)
                    .filter(
                        MacroNewsEvent.event_time_utc >= start_dt - timedelta(hours=2),
                        MacroNewsEvent.event_time_utc <= end_dt + timedelta(hours=2),
                    )
                    .all()
                )
                return [
                    {
                        "id": ev.id,
                        "event_time_utc": ev.event_time_utc if ev.event_time_utc.tzinfo else ev.event_time_utc.replace(tzinfo=timezone.utc),
                        "currency": (ev.currency or "USD").upper(),
                        "title": ev.title,
                        "impact": (ev.impact or "HIGH").upper(),
                        "forecast": ev.forecast,
                        "previous": ev.previous,
                        "actual": ev.actual,
                    }
                    for ev in rows
                ]
            finally:
                if close_db:
                    db.close()
        except Exception as exc:
            logger.debug(f"Historical news preload note: {exc}")
            return []

    def _build_htf_views(
        self,
        df: pd.DataFrame,
        timeframe: str,
        mtf_dfs: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> Dict[str, pd.DataFrame]:
        """Prepare aligned real-bar HTF DataFrames (using provided MTF frames or resampling real bars)."""
        views: Dict[str, pd.DataFrame] = {}
        tf_up = timeframe.upper()
        if mtf_dfs:
            for k, v in mtf_dfs.items():
                if v is not None and not v.empty:
                    cp = v.copy()
                    cp["time"] = pd.to_datetime(cp["time"], utc=True)
                    views[k.upper()] = cp.sort_values("time").reset_index(drop=True)

        views.setdefault(tf_up, df)

        # Resample real bars upward only (never fabricate finer timeframes from coarser bars)
        tf_rank = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H2": 120, "H4": 240, "D1": 1440}
        src_rank = tf_rank.get(tf_up, 60)
        for target_tf in ("M15", "H1", "H2", "H4", "D1"):
            if target_tf not in views and tf_rank[target_tf] >= src_rank:
                views[target_tf] = resample_ohlcv(df, target_tf)
        return views

    @staticmethod
    def _slice_strict_past(tf_df: Optional[pd.DataFrame], cutoff_ts: pd.Timestamp) -> Optional[pd.DataFrame]:
        """Legacy helper: bars whose OPEN time <= cutoff_ts. NOT safe for higher timeframes
        (an in-progress bar is included with its final OHLC). Use _slice_closed() for decisions."""
        if tf_df is None or tf_df.empty:
            return None
        return tf_df[tf_df["time"] <= cutoff_ts]

    @classmethod
    def _slice_closed(
        cls,
        htf_views: Optional[Dict[str, pd.DataFrame]],
        tf_name: str,
        decision_ts: pd.Timestamp,
    ) -> Optional[pd.DataFrame]:
        """Return only bars of `tf_name` that were FULLY CLOSED at `decision_ts`.

        MT5/pandas bar timestamps are bar-OPEN times, so a bar is closed only when
        open_time + timeframe_duration <= decision_ts. This removes the look-ahead where an
        in-progress H1/H4/D1 bar was visible with its final high/low/close.
        """
        if not htf_views:
            return None
        tf_df = htf_views.get(tf_name.upper())
        if tf_df is None or tf_df.empty:
            return None
        minutes = _TF_MINUTES.get(tf_name.upper())
        if minutes is None:
            return tf_df[tf_df["time"] <= decision_ts].tail(LIVE_BAR_WINDOW)
        n_closed = int(tf_df["time"].searchsorted(decision_ts - pd.Timedelta(minutes=minutes), side="right"))
        return tf_df.iloc[max(0, n_closed - LIVE_BAR_WINDOW) : n_closed]

    def _evaluate_live_pipeline_gates(
        self,
        symbol: str,
        direction: str,
        mode: str,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float,
        bar_time_dt: datetime,
        bar_spread_pts: int,
        m15_atr_14: float,
        htf_consensus: str,
        htf_bias: str,
        spec: Any,
        historical_news: List[Dict[str, Any]],
        gate_rejections: Dict[str, int],
        gate_config: Dict[str, Any],
        extra_context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, str, Optional[str]]:
        """
        Delegate to single SSOT `gate_chain.evaluate` with `GateCapabilities.for_backtest(gate_config)`
        and count every rejection by gate name (V4 Phase 1.2).
        """
        core_spec = get_core_spec(symbol)
        max_spread_pts = int(
            gate_config.get("max_spread_points")
            or (core_spec.max_spread_points if core_spec else max(40, spec.default_spread_pts * 2))
        )
        eff_spread_pts = bar_spread_pts if bar_spread_pts > 0 else spec.default_spread_pts
        spread_price = eff_spread_pts * spec.tick_size

        cand = TradeCandidate(
            symbol=symbol,
            mode=mode,
            direction=direction,
            entry=entry,
            sl=sl,
            tp1=tp1,
            tp2=tp2,
            spread_points=eff_spread_pts,
            spread_price=spread_price,
            m15_atr_14=m15_atr_14,
            htf_consensus=htf_consensus,
            htf_bias=htf_bias,
            asset_class=spec.asset_class,
            digits=spec.digits,
            max_spread_points=max_spread_pts,
            source="BACKTEST",
            ref_time_utc=bar_time_dt,
            context=dict(extra_context or {}),
        )
        caps = GateCapabilities.for_backtest(gate_config)

        db = None
        close_db = False
        if caps.check_learned_rules:
            db = self._session
            if db is None:
                db = SessionLocal()
                close_db = True
        min_atr_mult_override = None
        sl_mode_u = str(gate_config.get("sl_mode") or "M15_STRUCTURE").upper()
        if sl_mode_u == "M5_ATR":
            min_atr_mult_override = 0.40
        elif sl_mode_u == "M1_SWEEP":
            min_atr_mult_override = 0.30

        try:
            res = gate_chain.evaluate(
                candidate=cand,
                capabilities=caps,
                db=db,
                historical_news=historical_news,
                min_atr_mult_override=min_atr_mult_override,
            )
        finally:
            if close_db and db is not None:
                db.close()

        if not res.allowed:
            gate_rejections[res.gate_name] = gate_rejections.get(res.gate_name, 0) + 1
            return False, res.gate_name, res.primary_reason
        return True, "OK", None

    def _generate_pipeline_signal(
        self,
        symbol: str,
        mode: str,
        cutoff_ts: pd.Timestamp,
        entry_ref: float,
        spread_price: float,
        htf_views: Dict[str, pd.DataFrame],
        primary_slice: pd.DataFrame,
        bar_spread_pts: int,
        max_spread_pts: int,
        bar_time_dt: datetime,
        gate_rejections: Dict[str, int],
        max_atr_mult_n: float = 6.0,
        sl_mode: str = "M15_STRUCTURE",
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        """
        Deterministically generate a live-equivalent setup from H4/H2/H1 consensus,
        M15 swing targets, and optional M1 trigger confirmation (ZERO look-ahead).
        """
        from backend.app.ai_brain.m1_trigger_watcher import evaluate_m1_trigger
        from backend.app.ai_brain.swing_structure_engine import (
            compute_htf_bias_consensus,
            compute_short_horizon_targets,
            consensus_for_mode,
        )

        # cutoff_ts is the DECISION time (close of the primary bar). Only fully closed bars are visible.
        df_h4 = self._slice_closed(htf_views, "H4", cutoff_ts)
        df_h2 = self._slice_closed(htf_views, "H2", cutoff_ts)
        df_h1 = self._slice_closed(htf_views, "H1", cutoff_ts)
        df_m15 = self._slice_closed(htf_views, "M15", cutoff_ts)
        df_m5 = self._slice_closed(htf_views, "M5", cutoff_ts)
        df_m1 = self._slice_closed(htf_views, "M1", cutoff_ts)
        df_d1 = self._slice_closed(htf_views, "D1", cutoff_ts)

        if df_m15 is None or len(df_m15) < 25:
            df_m15 = primary_slice

        # Missing/short HTF history => that TF is NEUTRAL (never substitute the primary TF for H4/H2/H1,
        # which would fake a multi-timeframe consensus during warm-up).
        cons = compute_htf_bias_consensus(
            df_h4=df_h4 if (df_h4 is not None and len(df_h4) >= 25) else None,
            df_h2=df_h2 if (df_h2 is not None and len(df_h2) >= 25) else None,
            df_h1=df_h1 if (df_h1 is not None and len(df_h1) >= 25) else None,
            exclude_forming=False,
            symbol=symbol,
        )
        htf_consensus = consensus_for_mode(cons, mode)
        htf_bias = cons["htf_bias"] if htf_consensus != "NEUTRAL" else "NEUTRAL_WAIT"

        meta = {
            "htf_consensus": htf_consensus,
            "htf_bias": htf_bias,
            "h1_structure": cons.get("h1_structure"),
            "m15_atr_14": 0.0,
            "adr_used_pct": 0.0,
            "dealing_range_pct": 50.0,
            "m15_swing_distance_r": 0.0,
        }

        if htf_consensus == "NEUTRAL":
            gate_rejections["HTF_CONSENSUS"] = gate_rejections.get("HTF_CONSENSUS", 0) + 1
            return None, meta

        direction = "BUY" if htf_consensus == "BULLISH" else "SELL"

        sh = compute_short_horizon_targets(
            symbol=symbol,
            direction=direction,
            entry=entry_ref,
            mode=mode,
            df_m15=df_m15,
            df_m5=df_m5,
            df_m1=df_m1,
            df_trigger=df_m15,
            df_h1=df_h1,
            df_h4=df_h4,
            df_d1=df_d1,
            exclude_forming=False,
            spread_price=spread_price,
            max_atr_mult_n=max_atr_mult_n,
            sl_mode=sl_mode,
        )
        m15_atr = float(sh.get("m15_atr_14", 0.0))
        meta["m15_atr_14"] = m15_atr
        adr_val = float(sh.get("adr_14", 0.0))
        if adr_val > 0 and len(df_m15) >= 10:
            day_rng = float(df_m15.tail(min(48, len(df_m15)))["high"].max() - df_m15.tail(min(48, len(df_m15)))["low"].min())
            meta["adr_used_pct"] = round((day_rng / adr_val) * 100.0, 1)
        if len(df_m15) >= 20:
            rh = float(df_m15.tail(40)["high"].max())
            rl = float(df_m15.tail(40)["low"].min())
            if rh > rl:
                meta["dealing_range_pct"] = round(((entry_ref - rl) / (rh - rl)) * 100.0, 1)

        if not sh.get("valid_target", False):
            gate_rejections["M15_NO_VALID_TARGET"] = gate_rejections.get("M15_NO_VALID_TARGET", 0) + 1
            return None, meta

        sl = float(sh["candidate_sl"])
        tp1 = float(sh["candidate_tp1"])
        tp2 = float(sh["candidate_tp2"])
        sl_dist = abs(entry_ref - sl)
        if sl_dist > 0:
            meta["m15_swing_distance_r"] = round(abs(tp1 - entry_ref) / sl_dist, 2)

        # Deterministic trigger confirmation: M1 via evaluate_m1_trigger when M1 data exists,
        # otherwise deterministic closed-bar displacement/momentum confirmation on primary slice.
        if df_m1 is not None and len(df_m1) >= 12:
            plan_stub = SimpleNamespace(
                direction=direction,
                zone_low=entry_ref - max(m15_atr * 0.5, sl_dist * 0.3),
                zone_high=entry_ref + max(m15_atr * 0.5, sl_dist * 0.3),
                invalidation_price=sl,
                required_trigger_type="M1_ANY",
                setup_archetype="CONTINUATION",
                expires_at_utc=bar_time_dt + timedelta(hours=2),
            )
            ev = evaluate_m1_trigger(
                plan=plan_stub,
                df_m1=df_m1,
                current_spread_points=bar_spread_pts,
                max_spread_points=max_spread_pts,
                news_blackout_active=False,
                current_htf_bias=htf_consensus,
                now_dt=bar_time_dt,
                exclude_forming=False,
            )
            if ev["action"] != "TRIGGER":
                gate_rejections["M1_TRIGGER"] = gate_rejections.get("M1_TRIGGER", 0) + 1
                return None, meta
        else:
            # Closed-candle directional displacement trigger on primary TF
            last_bar = primary_slice.iloc[-1]
            o, h, l, c = float(last_bar["open"]), float(last_bar["high"]), float(last_bar["low"]), float(last_bar["close"])
            rng = max(1e-9, h - l)
            body_pct = abs(c - o) / rng
            dir_ok = (c > o) if direction == "BUY" else (c < o)
            if not (dir_ok and body_pct >= 0.45):
                gate_rejections["TRIGGER_CANDLE"] = gate_rejections.get("TRIGGER_CANDLE", 0) + 1
                return None, meta

        return {
            "signal": direction,
            "mode": mode,
            "entry": entry_ref,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "reason": f"MTF {htf_consensus} + M15 targets ({sh.get('tp1_source')})",
        }, meta

    def _check_gemini_replay_approval(
        self,
        symbol: str,
        bar_time_iso: str,
        candidate_sig: Dict[str, Any],
        meta: Dict[str, Any],
        gemini_state: Dict[str, Any],
        gemini_callback: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> Tuple[bool, str]:
        """
        Optional Gemini replay gate (OFF by default).
        Strictly enforces hard call cap and caches responses by (symbol, bar_time, prompt_hash).
        """
        prompt_payload = {
            "symbol": symbol,
            "direction": candidate_sig["signal"],
            "mode": candidate_sig.get("mode", "SCALP"),
            "entry": round(float(candidate_sig["entry"]), 5),
            "sl": round(float(candidate_sig["sl"]), 5),
            "tp1": round(float(candidate_sig["tp1"]), 5),
            "tp2": round(float(candidate_sig["tp2"]), 5),
            "htf_consensus": meta.get("htf_consensus", "NEUTRAL"),
        }
        prompt_hash = hashlib.sha256(json.dumps(prompt_payload, sort_keys=True).encode()).hexdigest()[:16]
        cache_key = (symbol.upper(), bar_time_iso, prompt_hash)

        if cache_key in self._gemini_replay_cache:
            gemini_state["cache_hits"] += 1
            cached = self._gemini_replay_cache[cache_key]
            return bool(cached.get("approved", True)), str(cached.get("reason", "Cached Gemini replay"))

        if gemini_state["calls_used"] >= gemini_state["max_calls"]:
            gemini_state["cap_hits"] += 1
            return False, f"Gemini replay call cap ({gemini_state['max_calls']}) reached"

        gemini_state["calls_used"] += 1
        if gemini_callback is not None:
            resp = gemini_callback(prompt_payload) or {}
            approved = bool(resp.get("approved", True))
            reason = str(resp.get("reason", "Gemini replay callback"))
        else:
            # Deterministic offline-safe fallback if live Gemini key is not configured
            approved = True
            reason = "Gemini replay deterministic pass (no live callback supplied)"

        self._gemini_replay_cache[cache_key] = {"approved": approved, "reason": reason}
        return approved, reason

    def run_backtest(
        self,
        strategy_code: Optional[str],
        symbol: str,
        df: pd.DataFrame,
        timeframe: str = "H1",
        test_mode: str = "ACCOUNT_100",  # ACCOUNT_100, PER_TRADE_100, PIPELINE_REPLAY
        combine_mode: str = "STRATEGY_ONLY",  # STRATEGY_ONLY, AI_RULES_ONLY, STRATEGY_AS_TRIGGER, STRATEGY_AS_FILTER
        strategy_params: Optional[Dict[str, Any]] = None,
        strategy_id: Optional[int] = None,
        risk_pct: float = 1.0,
        leverage: int = 1000,
        slippage_points: Optional[int] = None,
        commission_per_lot: float = 0.0,
        save_to_db: bool = True,
        mtf_dfs: Optional[Dict[str, pd.DataFrame]] = None,
        use_position_manager_exits: Optional[bool] = None,
        use_gemini_replay: bool = False,
        gemini_max_calls: int = 20,
        gemini_callback: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        gate_config: Optional[Dict[str, Any]] = None,
        trade_mode: str = "SCALP",
        strict_data_validation: bool = False,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        sl_mode: str = "M15_STRUCTURE",
        exit_profile: Optional[Any] = None,
        initial_equity: float = 100.0,
    ) -> Dict[str, Any]:
        """Execute deterministic zero look-ahead bar-by-bar backtest."""
        c_mode = (combine_mode or "STRATEGY_ONLY").upper()
        if c_mode not in VALID_COMBINE_MODES:
            raise ValueError(f"Invalid combine_mode '{combine_mode}'. Must be one of {sorted(VALID_COMBINE_MODES)}.")

        mode_upper = (test_mode or "ACCOUNT_100").upper()
        if mode_upper == "PIPELINE_REPLAY" and c_mode == "STRATEGY_ONLY" and not strategy_code:
            c_mode = "AI_RULES_ONLY"

        if c_mode != "AI_RULES_ONLY" and not strategy_code:
            raise ValueError(f"combine_mode '{c_mode}' requires strategy_code.")

        spec = self.fee_engine.get_symbol_spec(symbol)
        is_crypto = spec.asset_class.upper() == "CRYPTO"

        # Data Quality Report & Integrity Validation (Phase 2 Module A + Phase 3.4)
        from backend.app.data_layer.data_quality import generate_data_quality_report

        quality_report = generate_data_quality_report(
            df,
            symbol=symbol,
            timeframe=timeframe,
            source="BACKTEST_INPUT",
            db=self._session,
            persist=False,
            allow_auto_sort=not strict_data_validation,
        )
        if strict_data_validation:
            if not quality_report.passed:
                raise ValueError(
                    f"OHLCV data integrity check failed (data quality report): {'; '.join(quality_report.issues)}"
                )
            ok_df, issues, cleaned = validate_ohlcv_dataframe(
                df, timeframe=timeframe, allow_auto_sort=False, is_24_7=is_crypto
            )
            if not ok_df or cleaned is None:
                raise ValueError(f"OHLCV data integrity check failed: {'; '.join(issues)}")
            df = cleaned
        else:
            required_cols = ["time", "open", "high", "low", "close"]
            for col in required_cols:
                if col not in df.columns:
                    raise ValueError(f"OHLCV DataFrame missing required column: '{col}'")
            df = df.copy()
            df["time"] = pd.to_datetime(df["time"], utc=True)
            if "spread" not in df.columns:
                df["spread"] = 0
            if "tick_volume" not in df.columns:
                df["tick_volume"] = 100
            df = df.sort_values("time").reset_index(drop=True)

        # Optional date slicing
        if date_from:
            df = df[df["time"] >= pd.to_datetime(date_from, utc=True)].reset_index(drop=True)
        if date_to:
            df = df[df["time"] <= pd.to_datetime(date_to, utc=True)].reset_index(drop=True)

        total_bars = len(df)
        if total_bars < 30:
            raise ValueError(f"Insufficient bars for backtesting ({total_bars} < 30).")

        # Determine whether to use exact PositionManager exit parity
        pm_exits = (
            bool(use_position_manager_exits)
            if use_position_manager_exits is not None
            else (mode_upper == "PIPELINE_REPLAY" or c_mode != "STRATEGY_ONLY")
        )

        # Sandbox only created when strategy_code is used
        sandbox: Optional[StrategySandbox] = None
        if c_mode != "AI_RULES_ONLY" and strategy_code:
            sandbox = StrategySandbox(strategy_code)

        htf_views = self._build_htf_views(df, timeframe, mtf_dfs) if (mode_upper == "PIPELINE_REPLAY" or c_mode != "STRATEGY_ONLY") else {}
        data_start_dt = _to_utc_datetime(df["time"].iloc[0])
        data_end_dt = _to_utc_datetime(df["time"].iloc[-1])
        historical_news = self._load_historical_news(data_start_dt, data_end_dt) if (mode_upper == "PIPELINE_REPLAY" or c_mode != "STRATEGY_ONLY") else []

        g_cfg = {
            "session_matrix": True,
            "news_blackout": True,
            "spread_filter": True,
            "geometry_rr": True,
            "htf_lock": True,
            "friday_gap": True,
            "learned_rules": True,
            "reentry_guard": True,
            "sl_mode": (sl_mode or "M15_STRUCTURE").upper(),
            **(gate_config or {}),
        }
        gate_rejections: Dict[str, int] = {}
        gemini_state = {"calls_used": 0, "cache_hits": 0, "cap_hits": 0, "max_calls": int(gemini_max_calls)}
        replay_label = "with Gemini replay" if use_gemini_replay else "deterministic"

        core_spec = get_core_spec(symbol)
        max_spread_pts = int(g_cfg.get("max_spread_points") or (core_spec.max_spread_points if core_spec else max(40, spec.default_spread_pts * 2)))

        # Simulation state
        account_equity = float(initial_equity)
        peak_equity = account_equity
        max_drawdown_pct = 0.0

        equity_curve = [{"time": str(df["time"].iloc[0]), "equity": round(account_equity, 2)}]
        trades: List[Dict[str, Any]] = []
        pending_signal: Optional[Dict[str, Any]] = None
        pending_meta: Dict[str, Any] = {}
        open_pos: Optional[Dict[str, Any]] = None
        recent_sl_trades: List[Dict[str, Any]] = []  # Track whether TP1 would have hit after SL (for Phase 4)

        try:
            for i in range(20, total_bars):
                current_bar = df.iloc[i]
                bar_ts = current_bar["time"]
                bar_time_dt = _to_utc_datetime(bar_ts)
                # Decisions are taken at the primary bar's CLOSE (bar_ts is its open time).
                decision_ts = bar_ts + pd.Timedelta(minutes=_TF_MINUTES.get((timeframe or "H1").upper(), 60))
                bar_open = float(current_bar["open"])
                bar_high = float(current_bar["high"])
                bar_low = float(current_bar["low"])
                bar_close = float(current_bar["close"])
                bar_spread = int(current_bar.get("spread", 0))

                # Track post-SL TP1 hit on recent stopped trades (for Phase 4 autopsy telemetry)
                for sl_tr in recent_sl_trades:
                    if not sl_tr.get("tp1_hit_after_sl") and sl_tr.get("_bars_after", 0) < 20:
                        sl_tr["_bars_after"] = sl_tr.get("_bars_after", 0) + 1
                        if sl_tr["direction"] == "BUY" and bar_high >= float(sl_tr.get("tp1", 1e18)):
                            sl_tr["tp1_hit_after_sl"] = True
                        elif sl_tr["direction"] == "SELL" and bar_low <= float(sl_tr.get("tp1", -1e18)):
                            sl_tr["tp1_hit_after_sl"] = True

                # -------------------------------------------------------------
                # 1. Manage Open Position against Current Bar (Exit Simulation)
                # -------------------------------------------------------------
                if open_pos is not None:
                    p_dir = open_pos["direction"]
                    p_entry = open_pos["entry_price"]
                    p_time = open_pos["entry_time"]
                    p_time_dt = _to_utc_datetime(p_time)
                    init_risk = abs(p_entry - open_pos["initial_sl"])

                    if pm_exits:
                        m15_past = self._slice_closed(htf_views, "M15", bar_ts) if htf_views else df.iloc[: i]
                        step = simulate_position_manager_bar_step(
                            open_pos=open_pos,
                            bar_high=bar_high,
                            bar_low=bar_low,
                            bar_close=bar_close,
                            bar_spread_points=bar_spread,
                            spec=spec,
                            m15_history_df=m15_past,
                            exit_profile=exit_profile,
                            bar_time_utc=bar_time_dt,
                        )
                        if step["tp1_partial"] and step["partial_lots"] > 0:
                            part_lots = step["partial_lots"]
                            p_tp1 = open_pos["tp1"]
                            friction_part = self.fee_engine.calculate_trade_friction(
                                symbol=symbol,
                                direction=p_dir,
                                lots=part_lots,
                                entry_price=p_entry,
                                exit_price=p_tp1,
                                entry_time=p_time_dt,
                                exit_time=bar_time_dt,
                                bar_spread_points=bar_spread,
                                slippage_points=slippage_points,
                                commission_per_lot=commission_per_lot,
                            )
                            tp1_r = round(abs(p_tp1 - p_entry) / init_risk, 2) if init_risk > 0 else 1.5
                            hold_min = round(max(0.0, (bar_time_dt - p_time_dt).total_seconds() / 60.0), 1)
                            trades.append({
                                "trade_id": len(trades) + 1,
                                "symbol": symbol,
                                "direction": p_dir,
                                "mode": open_pos["mode"],
                                "lots": part_lots,
                                "entry_price": p_entry,
                                "exit_price": p_tp1,
                                "sl": open_pos["initial_sl"],
                                "tp1": open_pos["tp1"],
                                "tp2": open_pos["tp2"],
                                "gross_pnl": friction_part["gross_pnl"],
                                "spread_cost": friction_part["spread_cost"],
                                "swap_cost": friction_part["swap_cost"],
                                "commission": friction_part["commission"],
                                "net_pnl": friction_part["net_pnl"],
                                "r_multiple": tp1_r,
                                "mae_r": open_pos.get("mae_r", 0.0),
                                "mfe_r": open_pos.get("mfe_r", 0.0),
                                "exit_reason": "PARTIAL_TP1",
                                "entry_time": str(p_time),
                                "exit_time": str(bar_ts),
                                "hold_minutes": hold_min,
                                "htf_bias": open_pos.get("htf_bias", "NEUTRAL"),
                                "session_tag": open_pos.get("session_tag", _infer_session_tag(p_time_dt)),
                                "spread_points": open_pos.get("entry_spread_points", bar_spread),
                                "m15_atr_14": open_pos.get("m15_atr_14", 0.0),
                                "adr_used_pct": open_pos.get("adr_used_pct", 0.0),
                                "dealing_range_pct": open_pos.get("dealing_range_pct", 50.0),
                                "m15_swing_distance_r": open_pos.get("m15_swing_distance_r", 0.0),
                                "tp1_hit_after_sl": False,
                                "source": "BACKTEST",
                            })
                            account_equity += friction_part["net_pnl"]

                        if step["sl_hit"] or step["tp2_hit"] or step.get("time_stop_hit"):
                            exit_price = step["exit_price"]
                            exit_reason = step["exit_reason"]
                            closed_lots = step["closed_lots"]
                            friction = self.fee_engine.calculate_trade_friction(
                                symbol=symbol,
                                direction=p_dir,
                                lots=closed_lots,
                                entry_price=p_entry,
                                exit_price=exit_price,
                                entry_time=p_time_dt,
                                exit_time=bar_time_dt,
                                bar_spread_points=bar_spread,
                                slippage_points=slippage_points,
                                commission_per_lot=commission_per_lot,
                            )
                            r_mult = 0.0
                            if init_risk > 0:
                                gain = (exit_price - p_entry) if p_dir == "BUY" else (p_entry - exit_price)
                                r_mult = round(gain / init_risk, 2)
                            hold_min = round(max(0.0, (bar_time_dt - p_time_dt).total_seconds() / 60.0), 1)
                            tr_rec = {
                                "trade_id": len(trades) + 1,
                                "symbol": symbol,
                                "direction": p_dir,
                                "mode": open_pos["mode"],
                                "lots": closed_lots,
                                "entry_price": p_entry,
                                "exit_price": exit_price,
                                "sl": open_pos["initial_sl"],
                                "tp1": open_pos["tp1"],
                                "tp2": open_pos["tp2"],
                                "gross_pnl": friction["gross_pnl"],
                                "spread_cost": friction["spread_cost"],
                                "swap_cost": friction["swap_cost"],
                                "commission": friction["commission"],
                                "net_pnl": friction["net_pnl"],
                                "r_multiple": r_mult,
                                "mae_r": open_pos.get("mae_r", 0.0),
                                "mfe_r": open_pos.get("mfe_r", 0.0),
                                "exit_reason": exit_reason,
                                "entry_time": str(p_time),
                                "exit_time": str(bar_ts),
                                "hold_minutes": hold_min,
                                "htf_bias": open_pos.get("htf_bias", "NEUTRAL"),
                                "session_tag": open_pos.get("session_tag", _infer_session_tag(p_time_dt)),
                                "spread_points": open_pos.get("entry_spread_points", bar_spread),
                                "m15_atr_14": open_pos.get("m15_atr_14", 0.0),
                                "adr_used_pct": open_pos.get("adr_used_pct", 0.0),
                                "dealing_range_pct": open_pos.get("dealing_range_pct", 50.0),
                                "m15_swing_distance_r": open_pos.get("m15_swing_distance_r", 0.0),
                                "tp1_hit_after_sl": False,
                                "source": "BACKTEST",
                            }
                            trades.append(tr_rec)
                            if exit_reason in ("SL_HIT", "BE_SL_HIT"):
                                recent_sl_trades.append(tr_rec)

                            account_equity += friction["net_pnl"]
                            peak_equity = max(peak_equity, account_equity)
                            if peak_equity > 0:
                                dd = ((peak_equity - account_equity) / peak_equity) * 100.0
                                max_drawdown_pct = max(max_drawdown_pct, dd)
                            equity_curve.append({"time": str(bar_ts), "equity": round(account_equity, 2)})
                            open_pos = None
                    else:
                        # Legacy STRATEGY_ONLY exit model (50% partial at TP1 for standard lots, BE shift for micro)
                        p_lots = open_pos["lots"]
                        p_sl = open_pos["sl"]
                        p_tp1 = open_pos["tp1"]
                        p_tp2 = open_pos["tp2"]
                        p_be = open_pos["be_price"]
                        is_micro = p_lots < (2.0 * spec.volume_step)

                        if init_risk > 0:
                            is_buy = p_dir == "BUY"
                            open_pos["mfe_r"] = round(
                                max(float(open_pos.get("mfe_r", 0.0)), max(0.0, ((bar_high - p_entry) if is_buy else (p_entry - bar_low)) / init_risk)),
                                2,
                            )
                            open_pos["mae_r"] = round(
                                max(float(open_pos.get("mae_r", 0.0)), max(0.0, ((p_entry - bar_low) if is_buy else (bar_high - p_entry)) / init_risk)),
                                2,
                            )

                        exit_occurred = False
                        exit_price = 0.0
                        exit_reason = ""
                        closed_lots = 0.0

                        if p_dir == "BUY":
                            if bar_low <= p_sl:
                                exit_price, exit_reason, closed_lots, exit_occurred = p_sl, "SL_HIT", p_lots, True
                            elif not open_pos["tp1_hit"] and bar_high >= p_tp1:
                                open_pos["tp1_hit"] = True
                                if is_micro:
                                    open_pos["sl"] = p_be
                                else:
                                    half_lots = round(np.floor((p_lots * 0.5) / spec.volume_step) * spec.volume_step, 4)
                                    if half_lots >= spec.volume_min:
                                        friction_half = self.fee_engine.calculate_trade_friction(
                                            symbol=symbol, direction="BUY", lots=half_lots,
                                            entry_price=p_entry, exit_price=p_tp1,
                                            entry_time=p_time_dt, exit_time=bar_time_dt,
                                            bar_spread_points=bar_spread, slippage_points=slippage_points,
                                            commission_per_lot=commission_per_lot,
                                        )
                                        hold_min = round(max(0.0, (bar_time_dt - p_time_dt).total_seconds() / 60.0), 1)
                                        trades.append({
                                            "trade_id": len(trades) + 1, "symbol": symbol, "direction": "BUY",
                                            "mode": open_pos["mode"], "lots": half_lots,
                                            "entry_price": p_entry, "exit_price": p_tp1,
                                            "sl": open_pos["initial_sl"], "tp1": p_tp1, "tp2": p_tp2,
                                            "gross_pnl": friction_half["gross_pnl"],
                                            "spread_cost": friction_half["spread_cost"],
                                            "swap_cost": friction_half["swap_cost"],
                                            "commission": friction_half["commission"],
                                            "net_pnl": friction_half["net_pnl"],
                                            "r_multiple": 1.5, "mae_r": open_pos.get("mae_r", 0.0),
                                            "mfe_r": open_pos.get("mfe_r", 0.0),
                                            "exit_reason": "PARTIAL_TP1",
                                            "entry_time": str(p_time), "exit_time": str(bar_ts),
                                            "hold_minutes": hold_min,
                                            "session_tag": _infer_session_tag(p_time_dt),
                                            "source": "BACKTEST",
                                        })
                                        account_equity += friction_half["net_pnl"]
                                        open_pos["lots"] = round(p_lots - half_lots, 4)
                                        open_pos["sl"] = p_be
                            if not exit_occurred and open_pos["tp1_hit"] and bar_high >= p_tp2:
                                exit_price, exit_reason, closed_lots, exit_occurred = p_tp2, "TP_HIT", open_pos["lots"], True
                        elif p_dir == "SELL":
                            if bar_high >= p_sl:
                                exit_price, exit_reason, closed_lots, exit_occurred = p_sl, "SL_HIT", p_lots, True
                            elif not open_pos["tp1_hit"] and bar_low <= p_tp1:
                                open_pos["tp1_hit"] = True
                                if is_micro:
                                    open_pos["sl"] = p_be
                                else:
                                    half_lots = round(np.floor((p_lots * 0.5) / spec.volume_step) * spec.volume_step, 4)
                                    if half_lots >= spec.volume_min:
                                        friction_half = self.fee_engine.calculate_trade_friction(
                                            symbol=symbol, direction="SELL", lots=half_lots,
                                            entry_price=p_entry, exit_price=p_tp1,
                                            entry_time=p_time_dt, exit_time=bar_time_dt,
                                            bar_spread_points=bar_spread, slippage_points=slippage_points,
                                            commission_per_lot=commission_per_lot,
                                        )
                                        hold_min = round(max(0.0, (bar_time_dt - p_time_dt).total_seconds() / 60.0), 1)
                                        trades.append({
                                            "trade_id": len(trades) + 1, "symbol": symbol, "direction": "SELL",
                                            "mode": open_pos["mode"], "lots": half_lots,
                                            "entry_price": p_entry, "exit_price": p_tp1,
                                            "sl": open_pos["initial_sl"], "tp1": p_tp1, "tp2": p_tp2,
                                            "gross_pnl": friction_half["gross_pnl"],
                                            "spread_cost": friction_half["spread_cost"],
                                            "swap_cost": friction_half["swap_cost"],
                                            "commission": friction_half["commission"],
                                            "net_pnl": friction_half["net_pnl"],
                                            "r_multiple": 1.5, "mae_r": open_pos.get("mae_r", 0.0),
                                            "mfe_r": open_pos.get("mfe_r", 0.0),
                                            "exit_reason": "PARTIAL_TP1",
                                            "entry_time": str(p_time), "exit_time": str(bar_ts),
                                            "hold_minutes": hold_min,
                                            "session_tag": _infer_session_tag(p_time_dt),
                                            "source": "BACKTEST",
                                        })
                                        account_equity += friction_half["net_pnl"]
                                        open_pos["lots"] = round(p_lots - half_lots, 4)
                                        open_pos["sl"] = p_be
                            if not exit_occurred and open_pos["tp1_hit"] and bar_low <= p_tp2:
                                exit_price, exit_reason, closed_lots, exit_occurred = p_tp2, "TP_HIT", open_pos["lots"], True

                        if exit_occurred:
                            friction = self.fee_engine.calculate_trade_friction(
                                symbol=symbol, direction=p_dir, lots=closed_lots,
                                entry_price=p_entry, exit_price=exit_price,
                                entry_time=p_time_dt, exit_time=bar_time_dt,
                                bar_spread_points=bar_spread, slippage_points=slippage_points,
                                commission_per_lot=commission_per_lot,
                            )
                            r_mult = 0.0
                            if init_risk > 0:
                                gain = (exit_price - p_entry) if p_dir == "BUY" else (p_entry - exit_price)
                                r_mult = round(gain / init_risk, 2)
                            hold_min = round(max(0.0, (bar_time_dt - p_time_dt).total_seconds() / 60.0), 1)
                            tr_rec = {
                                "trade_id": len(trades) + 1, "symbol": symbol, "direction": p_dir,
                                "mode": open_pos["mode"], "lots": closed_lots,
                                "entry_price": p_entry, "exit_price": exit_price,
                                "sl": open_pos["initial_sl"], "tp1": p_tp1, "tp2": p_tp2,
                                "gross_pnl": friction["gross_pnl"],
                                "spread_cost": friction["spread_cost"],
                                "swap_cost": friction["swap_cost"],
                                "commission": friction["commission"],
                                "net_pnl": friction["net_pnl"],
                                "r_multiple": r_mult, "mae_r": open_pos.get("mae_r", 0.0),
                                "mfe_r": open_pos.get("mfe_r", 0.0),
                                "exit_reason": exit_reason,
                                "entry_time": str(p_time), "exit_time": str(bar_ts),
                                "hold_minutes": hold_min,
                                "session_tag": _infer_session_tag(p_time_dt),
                                "tp1_hit_after_sl": False,
                                "source": "BACKTEST",
                            }
                            trades.append(tr_rec)
                            if exit_reason == "SL_HIT":
                                recent_sl_trades.append(tr_rec)

                            account_equity += friction["net_pnl"]
                            peak_equity = max(peak_equity, account_equity)
                            if peak_equity > 0:
                                dd = ((peak_equity - account_equity) / peak_equity) * 100.0
                                max_drawdown_pct = max(max_drawdown_pct, dd)
                            equity_curve.append({"time": str(bar_ts), "equity": round(account_equity, 2)})
                            open_pos = None

                # -------------------------------------------------------------
                # 2. Execute Pending Signal from Previous Bar Close (At Bar Open)
                # -------------------------------------------------------------
                if pending_signal is not None and open_pos is None:
                    sig = pending_signal
                    sig_meta = dict(pending_meta)
                    pending_signal = None
                    pending_meta = {}

                    sig_dir = sig["signal"].upper()
                    sig_sl = float(sig["sl"])
                    sig_tp1 = float(sig["tp1"])
                    sig_tp2 = float(sig["tp2"])
                    entry_exec_price = bar_open

                    # Guard against bar open gapping past SL
                    if (sig_dir == "BUY" and entry_exec_price <= sig_sl) or (sig_dir == "SELL" and entry_exec_price >= sig_sl):
                        gate_rejections["OPEN_GAP_PAST_SL"] = gate_rejections.get("OPEN_GAP_PAST_SL", 0) + 1
                    else:
                        eff_leverage = max(leverage, 500)
                        if mode_upper == "PER_TRADE_100":
                            ok_lots, calc_lots, _ = risk_engine.calculate_lot_size(
                                equity=100.0,
                                risk_pct=100.0,
                                entry_price=entry_exec_price,
                                sl_price=sig_sl,
                                contract_size=spec.contract_size,
                                tick_size=spec.tick_size,
                                tick_value=spec.tick_value,
                                volume_min=spec.volume_min,
                                volume_step=spec.volume_step,
                            )
                            if calc_lots < spec.volume_min:
                                calc_lots = spec.volume_min
                                ok_lots = True
                        else:
                            ok_lots, calc_lots, _ = risk_engine.calculate_lot_size(
                                equity=max(account_equity, 1.0),
                                risk_pct=risk_pct,
                                entry_price=entry_exec_price,
                                sl_price=sig_sl,
                                contract_size=spec.contract_size,
                                tick_size=spec.tick_size,
                                tick_value=spec.tick_value,
                                volume_min=spec.volume_min,
                                volume_step=spec.volume_step,
                            )
                            if calc_lots < spec.volume_min:
                                calc_lots = spec.volume_min
                                ok_lots = True
                            # USD notional via tick value, so JPY-quoted pairs are not treated as ~150x too large
                            notional = calc_lots * (entry_exec_price / spec.tick_size) * spec.tick_value
                            required_margin = notional / eff_leverage
                            margin_ok, _ = risk_engine.check_margin_ceiling(
                                equity=max(account_equity, 1.0),
                                margin_used=required_margin,
                                max_margin_pct=18.0,
                            )
                            if not margin_ok:
                                ok_lots = False
                                gate_rejections["MARGIN_CEILING"] = gate_rejections.get("MARGIN_CEILING", 0) + 1

                        if ok_lots and calc_lots >= spec.volume_min:
                            spread_buf = (bar_spread if bar_spread > 0 else spec.default_spread_pts) * spec.tick_size
                            be_target = (entry_exec_price + spread_buf) if sig_dir == "BUY" else (entry_exec_price - spread_buf)
                            open_pos = {
                                "direction": sig_dir,
                                "mode": sig.get("mode", trade_mode),
                                "lots": calc_lots,
                                "entry_price": entry_exec_price,
                                "sl": sig_sl,
                                "initial_sl": sig_sl,
                                "tp1": sig_tp1,
                                "tp2": sig_tp2,
                                "tp1_hit": False,
                                "be_locked": False,
                                "peak_r": 0.0,
                                "mae_r": 0.0,
                                "mfe_r": 0.0,
                                "tier_code": "TIER_0",
                                "be_price": round(be_target, spec.digits),
                                "entry_time": bar_ts,
                                "entry_spread_points": bar_spread if bar_spread > 0 else spec.default_spread_pts,
                                "htf_bias": sig_meta.get("htf_consensus", "NEUTRAL"),
                                "session_tag": _infer_session_tag(bar_time_dt),
                                "m15_atr_14": sig_meta.get("m15_atr_14", 0.0),
                                "adr_used_pct": sig_meta.get("adr_used_pct", 0.0),
                                "dealing_range_pct": sig_meta.get("dealing_range_pct", 50.0),
                                "m15_swing_distance_r": sig_meta.get("m15_swing_distance_r", 0.0),
                            }

                # -------------------------------------------------------------
                # 3. Signal Generation & Gate Filtering on Bar Close (Zero Look-Ahead)
                # -------------------------------------------------------------
                if open_pos is None and pending_signal is None and i < total_bars - 1:
                    sub_df = df.iloc[: i + 1]
                    spread_price = (bar_spread if bar_spread > 0 else spec.default_spread_pts) * spec.tick_size

                    cand_sig: Optional[Dict[str, Any]] = None
                    cand_meta: Dict[str, Any] = {}

                    if c_mode == "STRATEGY_ONLY":
                        try:
                            cand_sig = sandbox.evaluate(sub_df, params=strategy_params, timeout_sec=2.0) if sandbox else None
                        except Exception as e:
                            logger.debug(f"Evaluate failed at bar {i}: {e}")

                    elif c_mode == "AI_RULES_ONLY":
                        cand_sig, cand_meta = self._generate_pipeline_signal(
                            symbol=symbol, mode=trade_mode, cutoff_ts=decision_ts,
                            entry_ref=bar_close, spread_price=spread_price,
                            htf_views=htf_views, primary_slice=sub_df,
                            bar_spread_pts=bar_spread, max_spread_pts=max_spread_pts,
                            bar_time_dt=bar_time_dt, gate_rejections=gate_rejections,
                            sl_mode=str(g_cfg.get("sl_mode", "M15_STRUCTURE")),
                        )
                        if cand_sig is not None:
                            passed, _, _ = self._evaluate_live_pipeline_gates(
                                symbol=symbol, direction=cand_sig["signal"], mode=cand_sig["mode"],
                                entry=float(cand_sig["entry"]), sl=float(cand_sig["sl"]),
                                tp1=float(cand_sig["tp1"]), tp2=float(cand_sig["tp2"]),
                                bar_time_dt=bar_time_dt, bar_spread_pts=bar_spread,
                                m15_atr_14=float(cand_meta.get("m15_atr_14", 0.0)),
                                htf_consensus=cand_meta.get("htf_consensus", "NEUTRAL"),
                                htf_bias=cand_meta.get("htf_bias", "NEUTRAL_WAIT"),
                                spec=spec, historical_news=historical_news,
                                gate_rejections=gate_rejections, gate_config=g_cfg,
                                extra_context=cand_meta,
                            )
                            if not passed:
                                cand_sig = None

                    elif c_mode == "STRATEGY_AS_TRIGGER":
                        try:
                            strat_sig = sandbox.evaluate(sub_df, params=strategy_params, timeout_sec=2.0) if sandbox else None
                        except Exception as e:
                            logger.debug(f"Strategy trigger evaluate failed at bar {i}: {e}")
                            strat_sig = None
                        if strat_sig is not None:
                            from backend.app.ai_brain.swing_structure_engine import compute_htf_bias_consensus

                            df_h4 = self._slice_closed(htf_views, "H4", decision_ts)
                            df_h2 = self._slice_closed(htf_views, "H2", decision_ts)
                            df_h1 = self._slice_closed(htf_views, "H1", decision_ts)
                            df_m15 = self._slice_closed(htf_views, "M15", decision_ts)
                            if df_m15 is None or len(df_m15) < 15:
                                df_m15 = sub_df
                            cons = compute_htf_bias_consensus(
                                df_h4=df_h4 if (df_h4 is not None and len(df_h4) >= 25) else None,
                                df_h2=df_h2 if (df_h2 is not None and len(df_h2) >= 25) else None,
                                df_h1=df_h1 if (df_h1 is not None and len(df_h1) >= 25) else None,
                                exclude_forming=False,
                                symbol=symbol,
                            )
                            m15_atr_val = float(calc_atr(df_m15, 14).iloc[-1]) if len(df_m15) >= 15 else 0.0
                            cand_meta = {
                                "htf_consensus": cons["consensus"],
                                "htf_bias": cons["htf_bias"],
                                "m15_atr_14": m15_atr_val,
                            }
                            passed, _, _ = self._evaluate_live_pipeline_gates(
                                symbol=symbol,
                                direction=strat_sig["signal"],
                                mode=strat_sig.get("mode", trade_mode),
                                entry=float(strat_sig["entry"]),
                                sl=float(strat_sig["sl"]),
                                tp1=float(strat_sig["tp1"]),
                                tp2=float(strat_sig["tp2"]),
                                bar_time_dt=bar_time_dt,
                                bar_spread_pts=bar_spread,
                                m15_atr_14=m15_atr_val,
                                htf_consensus=cons["consensus"],
                                htf_bias=cons["htf_bias"],
                                spec=spec,
                                historical_news=historical_news,
                                gate_rejections=gate_rejections,
                                gate_config=g_cfg,
                                extra_context=cand_meta,
                            )
                            if passed:
                                cand_sig = strat_sig

                    elif c_mode == "STRATEGY_AS_FILTER":
                        pipe_sig, cand_meta = self._generate_pipeline_signal(
                            symbol=symbol, mode=trade_mode, cutoff_ts=decision_ts,
                            entry_ref=bar_close, spread_price=spread_price,
                            htf_views=htf_views, primary_slice=sub_df,
                            bar_spread_pts=bar_spread, max_spread_pts=max_spread_pts,
                            bar_time_dt=bar_time_dt, gate_rejections=gate_rejections,
                            sl_mode=str(g_cfg.get("sl_mode", "M15_STRUCTURE")),
                        )
                        if pipe_sig is not None:
                            passed, _, _ = self._evaluate_live_pipeline_gates(
                                symbol=symbol, direction=pipe_sig["signal"], mode=pipe_sig["mode"],
                                entry=float(pipe_sig["entry"]), sl=float(pipe_sig["sl"]),
                                tp1=float(pipe_sig["tp1"]), tp2=float(pipe_sig["tp2"]),
                                bar_time_dt=bar_time_dt, bar_spread_pts=bar_spread,
                                m15_atr_14=float(cand_meta.get("m15_atr_14", 0.0)),
                                htf_consensus=cand_meta.get("htf_consensus", "NEUTRAL"),
                                htf_bias=cand_meta.get("htf_bias", "NEUTRAL_WAIT"),
                                spec=spec, historical_news=historical_news,
                                gate_rejections=gate_rejections, gate_config=g_cfg,
                                extra_context=cand_meta,
                            )
                            if passed:
                                try:
                                    strat_vote = sandbox.evaluate(sub_df, params=strategy_params, timeout_sec=2.0) if sandbox else None
                                except Exception:
                                    strat_vote = None
                                if strat_vote is not None and str(strat_vote.get("signal", "")).upper() == pipe_sig["signal"]:
                                    cand_sig = pipe_sig
                                else:
                                    gate_rejections["STRATEGY_FILTER_VETO"] = gate_rejections.get("STRATEGY_FILTER_VETO", 0) + 1

                    # Post-exit cooldown + re-entry guard, same rules as the live gate chain
                    if cand_sig is not None and c_mode != "STRATEGY_ONLY" and g_cfg.get("reentry_guard", True):
                        re_gate = _reentry_block(trades, cand_sig, trade_mode, cand_meta.get("h1_structure"), bar_time_dt)
                        if re_gate:
                            gate_rejections[re_gate] = gate_rejections.get(re_gate, 0) + 1
                            cand_sig = None

                    # Optional Gemini Replay Gate (OFF by default)
                    if cand_sig is not None and use_gemini_replay:
                        g_ok, _ = self._check_gemini_replay_approval(
                            symbol=symbol,
                            bar_time_iso=bar_time_dt.isoformat(),
                            candidate_sig=cand_sig,
                            meta=cand_meta,
                            gemini_state=gemini_state,
                            gemini_callback=gemini_callback,
                        )
                        if not g_ok:
                            gate_rejections["GEMINI_REPLAY_VETO"] = gate_rejections.get("GEMINI_REPLAY_VETO", 0) + 1
                            cand_sig = None

                    if cand_sig is not None:
                        pending_signal = cand_sig
                        pending_meta = cand_meta
        finally:
            if sandbox is not None:
                sandbox.close()

        # Strip internal helper key from trades
        for tr in trades:
            tr.pop("_bars_after", None)

        # -------------------------------------------------------------
        # 4. KPI Aggregation & Return Package
        # -------------------------------------------------------------
        total_trades_count = len(trades)
        wins = [t for t in trades if t["net_pnl"] > 0]
        losses = [t for t in trades if t["net_pnl"] < 0]

        win_rate = (len(wins) / total_trades_count * 100.0) if total_trades_count > 0 else 0.0
        gross_pnl_total = sum(t["gross_pnl"] for t in trades)
        spread_total = sum(t["spread_cost"] for t in trades)
        swap_total = sum(t["swap_cost"] for t in trades)
        comm_total = sum(t["commission"] for t in trades)
        net_pnl_total = sum(t["net_pnl"] for t in trades)

        gross_wins = sum(t["gross_pnl"] for t in wins)
        gross_losses = abs(sum(t["gross_pnl"] for t in losses))
        from backend.app.strategy_factory.metrics import cap_profit_factor
        raw_pf = (gross_wins / gross_losses) if gross_losses > 0 else (10.0 if gross_wins > 0 else 0.0)
        profit_factor = cap_profit_factor(raw_pf)

        net_roi_pct = (net_pnl_total / 100.0) * 100.0
        avg_r = (sum(t["r_multiple"] for t in trades) / total_trades_count) if total_trades_count > 0 else 0.0
        avg_hold_min = (sum(float(t.get("hold_minutes", 0.0)) for t in trades) / total_trades_count) if total_trades_count > 0 else 0.0
        code_hash = hashlib.sha256((strategy_code or c_mode).encode("utf-8")).hexdigest()[:16]

        results: Dict[str, Any] = {
            "symbol": symbol,
            "timeframe": timeframe,
            "test_mode": mode_upper,
            "combine_mode": c_mode,
            "replay_mode_label": replay_label,
            "use_position_manager_exits": pm_exits,
            "capital_usd": 100.0,
            "bars_tested": total_bars,
            "data_start_utc": data_start_dt.isoformat(),
            "data_end_utc": data_end_dt.isoformat(),
            "code_hash": code_hash,
            "total_trades": total_trades_count,
            "win_trades": len(wins),
            "loss_trades": len(losses),
            "win_rate_pct": round(win_rate, 2),
            "profit_factor": round(profit_factor, 2),
            "gross_pnl_usd": round(gross_pnl_total, 2),
            "spread_cost_usd": round(spread_total, 2),
            "swap_cost_usd": round(swap_total, 2),
            "commission_cost_usd": round(comm_total, 2),
            "net_pnl_usd": round(net_pnl_total, 2),
            "net_roi_pct": round(net_roi_pct, 2),
            "max_dd_pct": round(max_drawdown_pct, 2),
            "average_r_multiple": round(avg_r, 2),
            "expectancy_r": round(avg_r, 2),
            "avg_hold_minutes": round(avg_hold_min, 1),
            "gate_settings": g_cfg,
            "gate_rejections": gate_rejections,
            "data_quality_report": quality_report.to_dict(),
            "gemini_replay": {
                "enabled": use_gemini_replay,
                "label": replay_label,
                "calls_used": gemini_state["calls_used"],
                "cache_hits": gemini_state["cache_hits"],
                "max_calls": gemini_state["max_calls"],
            },
            "trades": trades,
            "equity_curve": equity_curve,
            "strategy_code": strategy_code or "",
            "strategy_params": strategy_params,
        }

        if save_to_db:
            db_ctx = self._session if self._session is not None else None
            if db_ctx is not None:
                self._save_run(db_ctx, results, strategy_id)
            else:
                with SessionLocal() as db:
                    self._save_run(db, results, strategy_id)

        return results

    def run_walk_forward_backtest(
        self,
        strategy_code: Optional[str],
        symbol: str,
        df: pd.DataFrame,
        is_ratio: float = 0.70,
        save_to_db: bool = True,
        **kwargs,
    ) -> Dict[str, Any]:
        """Run a 70/30 chronological In-Sample / Out-of-Sample walk-forward split with overfitting detection."""
        df_sorted = df.copy()
        df_sorted["time"] = pd.to_datetime(df_sorted["time"], utc=True)
        df_sorted = df_sorted.sort_values("time").reset_index(drop=True)
        split_idx = int(len(df_sorted) * is_ratio)
        if split_idx < 30 or (len(df_sorted) - split_idx) < 30:
            raise ValueError(f"Walk-forward split requires >= 30 bars in both IS ({split_idx}) and OOS ({len(df_sorted) - split_idx}).")

        df_is = df_sorted.iloc[:split_idx].reset_index(drop=True)
        df_oos = df_sorted.iloc[split_idx:].reset_index(drop=True)

        full_res = self.run_backtest(strategy_code=strategy_code, symbol=symbol, df=df_sorted, save_to_db=False, **kwargs)
        is_res = self.run_backtest(strategy_code=strategy_code, symbol=symbol, df=df_is, save_to_db=False, **kwargs)
        oos_res = self.run_backtest(strategy_code=strategy_code, symbol=symbol, df=df_oos, save_to_db=False, **kwargs)

        def _compact(r: Dict[str, Any]) -> Dict[str, Any]:
            return {
                "bars": r["bars_tested"],
                "data_start_utc": r["data_start_utc"],
                "data_end_utc": r["data_end_utc"],
                "total_trades": r["total_trades"],
                "win_rate_pct": r["win_rate_pct"],
                "profit_factor": r["profit_factor"],
                "net_pnl_usd": r["net_pnl_usd"],
                "net_roi_pct": r["net_roi_pct"],
                "max_dd_pct": r["max_dd_pct"],
                "expectancy_r": r["expectancy_r"],
                "avg_hold_minutes": r["avg_hold_minutes"],
            }

        is_c = _compact(is_res)
        oos_c = _compact(oos_res)

        overfit_warning = False
        overfit_reason = "In-Sample and Out-of-Sample metrics are consistent."
        if is_c["net_pnl_usd"] > 0 and oos_c["net_pnl_usd"] < 0:
            overfit_warning = True
            overfit_reason = (
                f"Overfitting warning: Positive In-Sample PnL (${is_c['net_pnl_usd']:+.2f}, PF {is_c['profit_factor']}) "
                f"degraded to negative Out-of-Sample PnL (${oos_c['net_pnl_usd']:+.2f}, PF {oos_c['profit_factor']})."
            )
        elif is_c["profit_factor"] >= 1.5 and oos_c["profit_factor"] < (is_c["profit_factor"] * 0.60):
            overfit_warning = True
            overfit_reason = (
                f"Overfitting warning: In-Sample PF ({is_c['profit_factor']}) dropped >40% Out-of-Sample ({oos_c['profit_factor']})."
            )

        wf_summary = {
            "is_ratio": is_ratio,
            "oos_ratio": round(1.0 - is_ratio, 2),
            "in_sample": is_c,
            "out_of_sample": oos_c,
            "overfitting_warning": overfit_warning,
            "overfitting_reason": overfit_reason,
        }
        full_res["walk_forward"] = wf_summary

        if save_to_db:
            db_ctx = self._session if self._session is not None else None
            if db_ctx is not None:
                self._save_run(db_ctx, full_res, kwargs.get("strategy_id"))
            else:
                with SessionLocal() as db:
                    self._save_run(db, full_res, kwargs.get("strategy_id"))

        return full_res

    def run_parameter_sweep(
        self,
        strategy_code: str,
        symbol: str,
        df: pd.DataFrame,
        param_grid: Dict[str, List[Any]],
        max_combinations: int = 36,
        is_ratio: float = 0.70,
        **kwargs,
    ) -> Dict[str, Any]:
        """Sweep a parameter grid over 70/30 IS/OOS splits, ranking by OOS net PnL and flagging overfitting."""
        keys = list(param_grid.keys())
        value_lists = [v if isinstance(v, list) else [v] for v in param_grid.values()]
        combos = list(itertools.product(*value_lists))[:max_combinations]

        df_sorted = df.copy()
        df_sorted["time"] = pd.to_datetime(df_sorted["time"], utc=True)
        df_sorted = df_sorted.sort_values("time").reset_index(drop=True)
        split_idx = int(len(df_sorted) * is_ratio)
        if split_idx < 30 or (len(df_sorted) - split_idx) < 30:
            raise ValueError("Insufficient bars for 70/30 parameter sweep (need >= 30 bars per split).")

        df_is = df_sorted.iloc[:split_idx].reset_index(drop=True)
        df_oos = df_sorted.iloc[split_idx:].reset_index(drop=True)

        rows: List[Dict[str, Any]] = []
        for vals in combos:
            params = dict(zip(keys, vals))
            run_kw = {k: v for k, v in kwargs.items() if k not in ("strategy_params", "save_to_db")}
            is_r = self.run_backtest(strategy_code=strategy_code, symbol=symbol, df=df_is, strategy_params=params, save_to_db=False, **run_kw)
            oos_r = self.run_backtest(strategy_code=strategy_code, symbol=symbol, df=df_oos, strategy_params=params, save_to_db=False, **run_kw)

            overfit = bool(
                (is_r["net_pnl_usd"] > 0 and oos_r["net_pnl_usd"] < 0)
                or (is_r["profit_factor"] >= 1.5 and oos_r["profit_factor"] < is_r["profit_factor"] * 0.60)
            )
            rows.append({
                "params": params,
                "is_net_pnl_usd": is_r["net_pnl_usd"],
                "is_profit_factor": is_r["profit_factor"],
                "is_win_rate_pct": is_r["win_rate_pct"],
                "is_trades": is_r["total_trades"],
                "oos_net_pnl_usd": oos_r["net_pnl_usd"],
                "oos_profit_factor": oos_r["profit_factor"],
                "oos_win_rate_pct": oos_r["win_rate_pct"],
                "oos_trades": oos_r["total_trades"],
                "oos_max_dd_pct": oos_r["max_dd_pct"],
                "overfitting_warning": overfit,
            })

        rows.sort(key=lambda r: (r["oos_net_pnl_usd"], r["oos_profit_factor"]), reverse=True)
        return {
            "symbol": symbol,
            "combinations_tested": len(rows),
            "is_ratio": is_ratio,
            "best": rows[0] if rows else None,
            "results": rows,
        }

    def compare_combine_modes(
        self,
        strategy_code: Optional[str],
        symbol: str,
        df: pd.DataFrame,
        modes: Optional[List[str]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Run side-by-side comparison across combine_modes on the exact same historical data."""
        target_modes = modes or (
            ["STRATEGY_ONLY", "AI_RULES_ONLY", "STRATEGY_AS_TRIGGER", "STRATEGY_AS_FILTER"]
            if strategy_code
            else ["AI_RULES_ONLY"]
        )
        comparison: Dict[str, Any] = {}
        run_kw = {k: v for k, v in kwargs.items() if k not in ("combine_mode", "save_to_db")}
        for cm in target_modes:
            res = self.run_backtest(
                strategy_code=strategy_code if cm != "AI_RULES_ONLY" else None,
                symbol=symbol,
                df=df,
                combine_mode=cm,
                save_to_db=False,
                **run_kw,
            )
            comparison[cm] = {
                "combine_mode": cm,
                "replay_mode_label": res["replay_mode_label"],
                "total_trades": res["total_trades"],
                "win_rate_pct": res["win_rate_pct"],
                "profit_factor": res["profit_factor"],
                "net_pnl_usd": res["net_pnl_usd"],
                "net_roi_pct": res["net_roi_pct"],
                "max_dd_pct": res["max_dd_pct"],
                "expectancy_r": res["expectancy_r"],
                "avg_hold_minutes": res["avg_hold_minutes"],
                "gate_rejections": res["gate_rejections"],
            }
        return {"symbol": symbol, "bars_tested": len(df), "modes": comparison}

    def _save_run(self, db, results: Dict[str, Any], strategy_id: Optional[int]) -> int:
        """Persist backtest record and Phase 3 metadata into MySQL BacktestRun table."""
        ds = _to_utc_datetime(results["data_start_utc"]) if results.get("data_start_utc") else None
        de = _to_utc_datetime(results["data_end_utc"]) if results.get("data_end_utc") else None
        record = BacktestRun(
            strategy_id=strategy_id,
            symbol=results["symbol"],
            timeframe=results["timeframe"],
            test_mode=results["test_mode"],
            combine_mode=results.get("combine_mode", "STRATEGY_ONLY"),
            replay_mode_label=results.get("replay_mode_label", "deterministic"),
            data_start_utc=ds,
            data_end_utc=de,
            code_hash=results.get("code_hash"),
            gate_settings_json=json.dumps(results.get("gate_settings") or {}),
            gate_rejections_json=json.dumps(results.get("gate_rejections") or {}),
            is_oos_summary_json=json.dumps(results.get("walk_forward")) if results.get("walk_forward") else None,
            capital_usd=Decimal(str(results["capital_usd"])),
            total_trades=results["total_trades"],
            win_rate_pct=Decimal(str(results["win_rate_pct"])),
            gross_pnl_usd=Decimal(str(results["gross_pnl_usd"])),
            spread_cost_usd=Decimal(str(results["spread_cost_usd"])),
            swap_cost_usd=Decimal(str(results["swap_cost_usd"])),
            commission_cost_usd=Decimal(str(results["commission_cost_usd"])),
            net_pnl_usd=Decimal(str(results["net_pnl_usd"])),
            net_roi_pct=Decimal(str(results["net_roi_pct"])),
            max_dd_pct=Decimal(str(results["max_dd_pct"])),
            profit_factor=Decimal(str(results.get("profit_factor", 0.0))),
            strategy_code_snapshot=results.get("strategy_code"),
            params_json=json.dumps(results.get("strategy_params") or {}),
            trades_json=json.dumps(results["trades"]),
            created_at_utc=now_utc(),
        )
        db.add(record)
        db.commit()
        db.refresh(record)
        results["backtest_run_id"] = record.id
        return record.id


backtester = StrategyBacktester()
