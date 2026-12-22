"""Active Trade Protection, 4-Tier High-Water Mark (HWM) Ratchet & Live Reversal Monitor.

Runs every 10 seconds to enforce:
1. Tier 0 (peak_r < 0.60R): Keep initial structural SL untouched; forbid early clipping.
2. Tier 1 (peak_r >= 0.60R): Zero-Loss Breakeven Lock at Entry +/- (Spread + 0.05 * SL_dist).
3. Tier 2 (peak_r >= 0.80R): Anti-Giveback Profit Floor locking +0.45R.
4. Tier 3 (peak_r >= 1.00R): Pre-TP1 Lock ratcheting SL to +0.65R.
5. Tier 4 (TP1 or peak_r >= 1.30R): 70% Partial Scale-Out + 30% Runner Swing Pivot Trail
   (micro-lots < 2 * volume_min lock +0.75R SL).
6. 24-Hour Stale Swing & Wednesday Pre-Triple-Swap Time-Stop.
7. Live Adverse BOS Cut (-0.55R) & Profitable Reversal Exit (>= +0.55R).
"""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import mt5_epochs_to_utc, now_utc, to_ist_str
from backend.app.db.session import SessionLocal
from backend.app.db.models import TradeLedger
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.mt5_bridge.mt5_actor import mt5_actor
from backend.app.api.websocket import manager
from backend.app.strategy_lab.indicators import (
    atr as calc_atr,
    rsi as calc_rsi,
    swing_highs,
    swing_lows,
    detect_liquidity_sweep,
)
from backend.app.execution.exit_profiles import (
    ExitProfileConfig,
    PositionState,
    _compute_hwm_raw_candidate,
    compute_next_sl_detail,
    enforce_monotonic_sl,
    evaluate_weekend_or_stale_swing,
    ladder_floor_sl,
    ladder_leg_lots,
    next_ladder_target_reached,
)

logger = logging.getLogger(__name__)


def compute_hwm_target_sl(
    direction: str,
    entry_p: float,
    initial_sl: float,
    cur_sl: float,
    peak_r: float,
    spread_price: float,
    digits: int = 2,
    tp1_p: float = 0.0,
) -> Tuple[Optional[float], str, str]:
    """
    Deterministic 4-Tier High-Water Mark (HWM) Profit Protection Ladder.
    Delegates to shared `backend.app.execution.exit_profiles` (single source of truth).
    Returns (target_sl_if_upgrade_needed, tier_code, sl_floor_label).
    """
    raw_sl, tier_code, label = _compute_hwm_raw_candidate(
        direction=direction,
        entry_p=entry_p,
        initial_sl=initial_sl,
        peak_r=peak_r,
        spread_price=spread_price,
        tp1_p=tp1_p,
    )
    upgraded = enforce_monotonic_sl(
        direction=direction,
        current_sl=cur_sl,
        candidate_sl=raw_sl,
        current_price=0.0,
        digits=digits,
    )
    return upgraded, tier_code, label


def detect_adverse_bos_momentum(
    df: Optional[pd.DataFrame],
    direction: str,
    exclude_forming: bool = False,
) -> Dict[str, Any]:
    """
    Detect confirmed closed-candle opposing Break of Structure (BOS) + momentum displacement
    (body >= 65% of range, tick_vol_ratio >= 1.3x) against an open trade in drawdown.
    """
    if df is None or len(df) < 20:
        return {"detected": False, "reason": "Insufficient bars"}

    bars = df.iloc[:-1].copy() if (exclude_forming and len(df) > 20) else df.copy()
    last = bars.iloc[-1]
    o = float(last["open"])
    h = float(last["high"])
    l = float(last["low"])
    c = float(last["close"])
    rng = max(1e-9, h - l)
    body_pct = abs(c - o) / rng

    vols = bars["tick_volume"].astype(float) if "tick_volume" in bars.columns else pd.Series([1.0] * len(bars))
    avg_vol = float(vols.iloc[-15:-1].mean()) if len(vols) >= 15 else float(vols.mean())
    vol_ratio = float(vols.iloc[-1]) / max(1.0, avg_vol)

    prior = bars.iloc[-11:-1]
    is_buy = direction.upper() == "BUY"
    if is_buy:
        prior_low = float(prior["low"].min())
        bos_ok = (c < prior_low) and (c < o)
    else:
        prior_high = float(prior["high"].max())
        bos_ok = (c > prior_high) and (c > o)

    momentum_ok = body_pct >= 0.65 and vol_ratio >= 1.3
    detected = bool(bos_ok and momentum_ok)
    return {
        "detected": detected,
        "bar_high": h,
        "bar_low": l,
        "body_pct": round(body_pct * 100.0, 1),
        "vol_ratio": round(vol_ratio, 2),
        "reason": f"Adverse BOS ({body_pct*100:.0f}% body, {vol_ratio:.2f}x vol)" if detected else "No adverse BOS",
    }


def detect_profitable_reversal_signal(
    df: Optional[pd.DataFrame],
    direction: str,
    entry_p: float,
    cur_p: float,
    tp1_p: float = 0.0,
    exclude_forming: bool = False,
) -> Dict[str, Any]:
    """
    Evaluate newly closed trigger_tf candle for confirmed reversal signals on profitable trades:
    (a) Liquidity Sweep + Rejection Engulfing (>= 80% to TP1 or local sweep + opposing wick >= 55% / body >= 65%)
    (b) LTF Market Structure Shift (MSS): breaks last Higher Low (BUY) or Lower High (SELL) with RSI divergence.
    """
    if df is None or len(df) < 20:
        return {"triggered": False, "signal_type": "NONE", "reason": "Insufficient bars"}

    bars = df.iloc[:-1].copy() if (exclude_forming and len(df) > 20) else df.copy()
    last = bars.iloc[-1]
    o = float(last["open"])
    h = float(last["high"])
    l = float(last["low"])
    c = float(last["close"])
    rng = max(1e-9, h - l)
    body_pct = abs(c - o) / rng

    is_buy = direction.upper() == "BUY"
    sweeps = detect_liquidity_sweep(bars, lookback=15)
    recent_sweep = int(sweeps.iloc[-1]) if len(sweeps) > 0 else 0

    near_tp1 = False
    if tp1_p and tp1_p > 0 and entry_p > 0:
        tp1_dist = abs(tp1_p - entry_p)
        cur_dist = (cur_p - entry_p) if is_buy else (entry_p - cur_p)
        if tp1_dist > 0 and (cur_dist / tp1_dist) >= 0.80:
            near_tp1 = True

    if is_buy:
        upper_wick_pct = (h - max(o, c)) / rng
        opposing_candle = (c < o) and (upper_wick_pct >= 0.55 or body_pct >= 0.65)
        sweep_reversal = (recent_sweep == -1 or near_tp1) and opposing_candle
    else:
        lower_wick_pct = (min(o, c) - l) / rng
        opposing_candle = (c > o) and (lower_wick_pct >= 0.55 or body_pct >= 0.65)
        sweep_reversal = (recent_sweep == 1 or near_tp1) and opposing_candle

    # LTF Market Structure Shift (MSS) + RSI momentum roll-over
    rsi_vals = calc_rsi(bars["close"].astype(float), 14)
    cur_rsi = float(rsi_vals.iloc[-1]) if len(rsi_vals) > 0 and not pd.isna(rsi_vals.iloc[-1]) else 50.0
    prev_rsi = float(rsi_vals.iloc[-4]) if len(rsi_vals) >= 4 and not pd.isna(rsi_vals.iloc[-4]) else cur_rsi

    prior_window = bars.iloc[-8:-1]
    if is_buy:
        last_hl = float(prior_window["low"].min())
        mss_triggered = (c < last_hl) and (c < o) and (cur_rsi < prev_rsi or cur_rsi >= 68.0)
    else:
        last_lh = float(prior_window["high"].max())
        mss_triggered = (c > last_lh) and (c > o) and (cur_rsi > prev_rsi or cur_rsi <= 32.0)

    if mss_triggered:
        return {
            "triggered": True,
            "signal_type": "LTF_MSS",
            "bar_high": h,
            "bar_low": l,
            "reason": f"LTF MSS break against {direction} (RSI {prev_rsi:.1f}->{cur_rsi:.1f})",
        }
    if sweep_reversal:
        return {
            "triggered": True,
            "signal_type": "SWEEP_REJECTION",
            "bar_high": h,
            "bar_low": l,
            "reason": f"Liquidity Sweep / TP1 zone opposing rejection on {direction}",
        }

    return {
        "triggered": False,
        "signal_type": "NONE",
        "bar_high": h,
        "bar_low": l,
        "reason": "Trend Intact",
    }


def lab_exit_config(trade: Any) -> Optional[ExitProfileConfig]:
    """Backtested exit rules stored on a Strategy Lab trade, or None for every other trade."""
    raw = getattr(trade, "exit_profile_json", None)
    if not raw:
        return None
    try:
        return ExitProfileConfig.from_dict(json.loads(raw))
    except Exception as exc:
        logger.warning(f"Trade #{getattr(trade, 'id', '?')} exit profile unreadable, using the default: {exc}")
        return None


def lab_swing_targets(trade: Any) -> List[float]:
    raw = getattr(trade, "targets_json", None)
    if not raw:
        return []
    try:
        return [float(t) for t in json.loads(raw) if float(t) > 0]
    except Exception:
        return []


def bars_since_open(df: Optional[pd.DataFrame], opened_at_utc: Optional[datetime]) -> int:
    """Closed bars that started after the trade opened (weekend hours do not count)."""
    if df is None or opened_at_utc is None or "time" not in df.columns:
        return 0
    opened = opened_at_utc if opened_at_utc.tzinfo is not None else opened_at_utc.replace(tzinfo=timezone.utc)
    return int((pd.Series(mt5_epochs_to_utc(df["time"])) >= pd.Timestamp(opened)).sum())


class PositionManager:
    """Monitors live active positions and executes institutional trade protection rules."""

    def __init__(self):
        self._running: bool = False
        self._task: Optional[asyncio.Task] = None
        # Live telemetry cache keyed by MT5 ticket/position_id
        self._hwm_cache: Dict[int, Dict[str, Any]] = {}
        self._profile_states: Dict[int, PositionState] = {}
        self._default_exit_profile: ExitProfileConfig = ExitProfileConfig()
        self._live_events: List[Dict[str, Any]] = []

    def get_position_telemetry(self, ticket: int) -> Dict[str, Any]:
        """Return cached HWM R, SL floor label, and reversal watch status for a ticket."""
        return self._hwm_cache.get(ticket, {})

    def hydrate_hwm_from_db(self, db: Optional[Session] = None) -> int:
        """
        Hydrate in-memory HWM cache from MySQL TradeLedger on boot/reload so a backend restart
        never forgets a previously reached peak_r or locked profit floor.
        """
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        loaded = 0
        try:
            open_trades = (
                db.query(TradeLedger)
                .filter(TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]))
                .all()
            )
            for t in open_trades:
                tkt = int(t.position_id)
                peak_r = float(t.peak_unrealized_r or 0.0)
                peak_usd = float(t.peak_unrealized_usd or 0.0)
                if peak_r > 0.0 or peak_usd > 0.0 or t.status == "PARTIAL_TP1":
                    _, tier_code, sl_floor = compute_hwm_target_sl(
                        direction=t.direction,
                        entry_p=float(t.entry_price or 0.0),
                        initial_sl=float(t.initial_sl or t.sl or 0.0),
                        cur_sl=float(t.sl or 0.0),
                        peak_r=peak_r,
                        spread_price=0.0,
                        digits=2,
                    )
                    if t.status == "PARTIAL_TP1":
                        sl_floor = "70% BANKED · TRAILING"
                    existing = self._hwm_cache.get(tkt, {})
                    self._hwm_cache[tkt] = {
                        "current_r": existing.get("current_r", round(peak_r, 2)),
                        "peak_r": round(max(peak_r, float(existing.get("peak_r", 0.0))), 2),
                        "peak_usd": round(max(peak_usd, float(existing.get("peak_usd", 0.0))), 2),
                        "sl_floor_label": sl_floor,
                        "reversal_watch": existing.get("reversal_watch", "Trend Intact"),
                        "tier_code": tier_code,
                    }
                    loaded += 1
            return loaded
        except Exception as e:
            logger.debug(f"HWM DB hydration note: {e}")
            return loaded
        finally:
            if close_db:
                db.close()

    def get_recent_events(self, limit: int = 30) -> List[Dict[str, Any]]:
        """Return recent SL ratchet and reversal monitor events."""
        return self._live_events[:limit]

    def _record_event(self, event: Dict[str, Any]) -> None:
        self._live_events.insert(0, event)
        if len(self._live_events) > 60:
            self._live_events = self._live_events[:60]

    @staticmethod
    def can_auto_rule_exit(
        current_r: float,
        has_tier1_news_10m: bool = False,
        has_htf_bos_against: bool = False,
    ) -> Tuple[bool, str]:
        """
        Protect the +0.15R to +1.00R Profit Expansion Zone.
        AUTO_RULE_EXIT is FORBIDDEN between +0.15R and +0.99R unless:
        (a) Tier-1 high-impact NEWS shock is within 10 minutes, OR
        (b) Confirmed H1/H4 opposing Break of Structure (BOS) closes against the trade.
        """
        if 0.15 <= current_r < 1.00:
            if has_tier1_news_10m:
                return True, "ALLOWED_TIER1_NEWS_10M"
            if has_htf_bos_against:
                return True, "ALLOWED_HTF_BOS_AGAINST"
            return (
                False,
                f"BLOCKED_ANTI_CLIPPING: Trade at +{current_r:.2f}R is inside protected [+0.15R, +1.00R) expansion zone.",
            )
        return True, "OK"

    @staticmethod
    def compute_runner_trail_sl(
        is_buy: bool,
        swing_pivot: float,
        atr_val: float,
        digits: int = 2,
    ) -> float:
        """Trail remaining 30% runner behind confirmed M15/H1 fractal swing pivot (+/- 0.15 * ATR)."""
        offset = 0.15 * max(0.0, atr_val)
        raw = (swing_pivot - offset) if is_buy else (swing_pivot + offset)
        return round(raw, digits)

    @staticmethod
    def evaluate_swing_time_stop(
        trade: TradeLedger,
        current_r: float,
        now_dt: Optional[datetime] = None,
        is_24_7: bool = False,
    ) -> Tuple[bool, str, str]:
        """
        Evaluate 24-Hour Stale Swing & Wednesday Pre-Triple-Swap Time-Stop
        via shared `evaluate_weekend_or_stale_swing`.
        """
        return evaluate_weekend_or_stale_swing(
            mode=trade.mode or "",
            opened_at_utc=trade.opened_at_utc,
            current_r=current_r,
            now_dt=now_dt or now_utc(),
            is_24_7=is_24_7,
        )

    async def manage_active_positions(
        self,
        db: Optional[Session] = None,
        exit_profile: Optional[ExitProfileConfig] = None,
    ) -> List[Dict[str, Any]]:
        """
        Inspect all OPEN / PARTIAL_TP1 positions in MT5 and apply the configured
        ExitProfileConfig (default: 4-Tier HWM Ratchet, 70% Scale-Out at TP1,
        and M15 Fractal Swing Runner Trailing) using shared `exit_profiles` functions.
        """
        import MetaTrader5 as mt5

        if not mt5_connector.is_connected:
            return []

        base_cfg = (
            exit_profile
            if isinstance(exit_profile, ExitProfileConfig)
            else (ExitProfileConfig.from_dict(exit_profile) if exit_profile else self._default_exit_profile)
        )

        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        actions_taken = []

        try:
            if not self._hwm_cache:
                self.hydrate_hwm_from_db(db=db)

            open_trades = (
                db.query(TradeLedger)
                .filter(TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]))
                .all()
            )

            if not open_trades:
                return []

            def _inspect_and_modify():
                if not mt5.terminal_info():
                    return []

                live_positions = mt5.positions_get()
                if not live_positions:
                    return []

                pos_map = {p.ticket: p for p in live_positions}
                # Prune stale per-ticket profile states for closed positions
                for stale_tkt in [t for t in list(self._profile_states.keys()) if t not in pos_map]:
                    self._profile_states.pop(stale_tkt, None)

                modifications = []

                for trade in open_trades:
                    pos = pos_map.get(trade.position_id)
                    if not pos:
                        continue

                    # Strategy Lab trades carry the exit rules they were backtested with
                    lab_cfg = lab_exit_config(trade)
                    cfg = lab_cfg or base_cfg
                    lab_targets = lab_swing_targets(trade)

                    entry_p = float(pos.price_open)
                    cur_p = float(pos.price_current)
                    cur_sl = float(pos.sl)
                    cur_tp = float(pos.tp)
                    initial_sl = float(trade.initial_sl or trade.sl or 0.0)
                    initial_sl_dist = abs(entry_p - initial_sl) if initial_sl > 0 else 0.0

                    if initial_sl_dist <= 0:
                        self._hwm_cache[pos.ticket] = {
                            "current_r": 0.0,
                            "peak_r": 0.0,
                            "peak_usd": max(0.0, float(pos.profit)),
                            "sl_floor_label": "NO SL" if cur_sl == 0 else "Manual SL",
                            "reversal_watch": "Unprotected" if cur_sl == 0 else "Trend Intact",
                        }
                        continue

                    sym = pos.symbol
                    info = mt5.symbol_info(sym)
                    digits = getattr(info, "digits", 2)
                    vol_min = getattr(info, "volume_min", 0.01)
                    vol_step = getattr(info, "volume_step", 0.01)

                    tick = mt5.symbol_info_tick(sym)
                    from backend.app.core.instruments import get_point_size, get_symbol_spec
                    spread_price = (tick.ask - tick.bid) if tick else get_point_size(sym, digits=digits)

                    is_buy = trade.direction == "BUY"
                    current_move = (cur_p - entry_p) if is_buy else (entry_p - cur_p)
                    current_r = current_move / initial_sl_dist

                    prev_peak_r = max(
                        float(trade.peak_unrealized_r or 0.0),
                        float(self._hwm_cache.get(pos.ticket, {}).get("peak_r", 0.0)),
                    )
                    peak_r = max(prev_peak_r, current_r)
                    prev_peak_usd = max(
                        float(trade.peak_unrealized_usd or 0.0),
                        float(self._hwm_cache.get(pos.ticket, {}).get("peak_usd", 0.0)),
                    )
                    peak_usd = max(prev_peak_usd, float(pos.profit))

                    tp1_p = float(trade.tp1 or 0.0)
                    tp2_p = float(trade.tp2 or cur_tp or 0.0)
                    spec = get_symbol_spec(sym)
                    is_crypto_24_7 = bool(spec and spec.is_24_7)

                    # Maintain per-ticket PositionState for shared exit-profile evaluation
                    pstate = self._profile_states.get(pos.ticket)
                    if pstate is None:
                        pstate = PositionState(
                            direction=trade.direction,
                            entry_price=entry_p,
                            initial_sl=initial_sl,
                            current_sl=cur_sl,
                            tp1=tp1_p,
                            tp2=tp2_p,
                            lots=float(pos.volume),
                            initial_lots=float((trade.initial_lots if lab_targets else None) or pos.volume),
                            peak_r=peak_r,
                            highest_high=max(entry_p, cur_p),
                            lowest_low=min(entry_p, cur_p),
                            tp1_hit=(trade.status == "PARTIAL_TP1" or (bool(lab_targets) and int(trade.targets_hit or 0) > 0)),
                            be_locked=(trade.status == "PARTIAL_TP1"),
                            parabolic_af=float(cfg.parabolic_step),
                            parabolic_sar=cur_sl if cur_sl > 0 else initial_sl,
                            opened_at_utc=trade.opened_at_utc,
                            symbol=sym,
                            mode=trade.mode or "SCALP",
                            is_24_7=is_crypto_24_7,
                            targets=lab_targets,
                            targets_hit=int(trade.targets_hit or 0) if lab_targets else 0,
                        )
                        self._profile_states[pos.ticket] = pstate
                    else:
                        made_new_ext = False
                        if is_buy and cur_p > pstate.highest_high:
                            pstate.highest_high = cur_p
                            made_new_ext = True
                        elif (not is_buy) and (pstate.lowest_low <= 0.0 or cur_p < pstate.lowest_low):
                            pstate.lowest_low = cur_p
                            made_new_ext = True
                        pstate.current_sl = cur_sl
                        pstate.lots = float(pos.volume)
                        pstate.peak_r = max(pstate.peak_r, peak_r)
                        pstate.tp1 = tp1_p
                        pstate.tp2 = tp2_p
                        pstate.tp1_hit = pstate.tp1_hit or (trade.status == "PARTIAL_TP1")
                        if cfg.trail_mode == "PARABOLIC_STEP" and made_new_ext:
                            pstate.parabolic_af = min(
                                float(cfg.parabolic_max),
                                (pstate.parabolic_af or float(cfg.parabolic_step)) + float(cfg.parabolic_step),
                            )

                    # Fetch closed M15 bars once if needed by exit profile or runner trail
                    reached_tp1 = (
                        (tp1_p > 0 and ((is_buy and cur_p >= tp1_p) or (not is_buy and cur_p <= tp1_p)))
                        or (tp1_p <= 0 and peak_r >= 1.30)
                    )
                    need_bars = (
                        cfg.trail_mode in ("ATR_CHANDELIER", "SWING_PIVOT")
                        or pstate.tp1_hit
                        or reached_tp1
                        or (lab_cfg is not None and cfg.time_stop_bars > 0)
                    )
                    df_m15_closed: Optional[pd.DataFrame] = None
                    if need_bars:
                        try:
                            bars_tf, bars_n = mt5.TIMEFRAME_M15, 60
                            if lab_cfg is not None:
                                bars_tf = getattr(mt5, f"TIMEFRAME_{trade.signal_tf or 'M15'}", mt5.TIMEFRAME_M15)
                                bars_n = max(60, int(cfg.time_stop_bars) + 5)
                            rates = mt5.copy_rates_from_pos(sym, bars_tf, 0, bars_n)
                            if rates is not None and len(rates) >= 20:
                                df_all = pd.DataFrame(rates)
                                df_m15_closed = df_all.iloc[:-1] if len(df_all) > 20 else df_all
                        except Exception:
                            df_m15_closed = None

                    # -------------------------------------------------------------
                    # SHARED EXIT PROFILE: Pre-TP1 Stop Management (Tiers 1-3 / Trail)
                    # -------------------------------------------------------------
                    target_sl, tier_code, sl_floor_label = compute_next_sl_detail(
                        position_state=pstate,
                        bars=df_m15_closed,
                        params=cfg,
                        current_price=cur_p,
                        spread_price=spread_price,
                        digits=digits,
                    )
                    pstate.tier_code = tier_code

                    if pstate.tp1_hit:
                        sl_floor_label = (
                            f"{cfg.partial_pct_at_tp1}% BANKED · TRAILING"
                            if cfg.partial_pct_at_tp1 > 0
                            else "RUNNER TRAILING"
                        )

                    rev_watch = "Approaching TP1" if (tp1_p > 0 and current_r >= 0.90) else "Trend Intact"
                    self._hwm_cache[pos.ticket] = {
                        "current_r": round(current_r, 2),
                        "peak_r": round(peak_r, 2),
                        "peak_usd": round(peak_usd, 2),
                        "sl_floor_label": sl_floor_label,
                        "reversal_watch": rev_watch,
                        "tier_code": tier_code,
                    }

                    # Persist HWM peak in modification payload for DB sync
                    if peak_r > float(trade.peak_unrealized_r or 0.0) or peak_usd > float(trade.peak_unrealized_usd or 0.0):
                        modifications.append({
                            "action": "UPDATE_HWM_PEAK",
                            "trade_id": trade.id,
                            "peak_r": round(peak_r, 2),
                            "peak_usd": round(peak_usd, 2),
                        })

                    allow_pre_tp1_upgrade = (
                        (not pstate.tp1_hit)
                        and ((not reached_tp1) if cfg.trail_mode == "HWM_TIERS" else True)
                    )
                    if target_sl is not None and allow_pre_tp1_upgrade:
                        req = {
                            "action": mt5.TRADE_ACTION_SLTP,
                            "position": pos.ticket,
                            "symbol": sym,
                            "sl": target_sl,
                            "tp": cur_tp,
                        }
                        res = mt5.order_send(req)
                        if res and res.retcode == 10009:
                            act_name = "AUTO_BREAKEVEN" if tier_code == "TIER_1_BE" else "HWM_RATCHET_LOCK"
                            modifications.append({
                                "action": act_name,
                                "tier_code": tier_code,
                                "sl_floor_label": sl_floor_label,
                                "trade_id": trade.id,
                                "ticket": pos.ticket,
                                "symbol": sym,
                                "new_sl": target_sl,
                                "current_r": round(current_r, 2),
                                "peak_r": round(peak_r, 2),
                            })
                            cur_sl = target_sl
                            pstate.current_sl = cur_sl
                            if cfg.trail_mode == "PARABOLIC_STEP":
                                pstate.parabolic_sar = cur_sl
                            if tier_code != "TIER_0":
                                pstate.be_locked = True

                    # -------------------------------------------------------------
                    # 24H STALE SWING & WEDNESDAY PRE-TRIPLE-SWAP TIME-STOP
                    # -------------------------------------------------------------
                    ts_hit, ts_action, ts_reason = (False, "NONE", "OK")
                    if cfg.weekend_triple_swap_exit:
                        ts_hit, ts_action, ts_reason = self.evaluate_swing_time_stop(
                            trade=trade,
                            current_r=current_r,
                            is_24_7=is_crypto_24_7,
                        )
                    if (
                        lab_cfg is not None
                        and not ts_hit
                        and cfg.time_stop_bars > 0
                        and not pstate.tp1_hit
                        and bars_since_open(df_m15_closed, trade.opened_at_utc) >= cfg.time_stop_bars
                    ):
                        ts_hit, ts_action, ts_reason = True, "CLOSE", "TIME_STOP_BARS"
                    if ts_hit:
                        if ts_action == "CLOSE":
                            from backend.app.mt5_bridge.order_executor import select_filling_mode
                            filling = select_filling_mode(mt5, info)
                            close_action = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
                            close_price = (tick.bid if is_buy else tick.ask) if tick else cur_p
                            c_res = mt5.order_send({
                                "action": mt5.TRADE_ACTION_DEAL,
                                "position": pos.ticket,
                                "symbol": sym,
                                "volume": float(pos.volume),
                                "type": close_action,
                                "price": round(close_price, digits),
                                "deviation": 20,
                                "magic": pos.magic,
                                "type_filling": filling,
                                "comment": ts_reason,
                            })
                            if c_res and c_res.retcode == 10009:
                                modifications.append({
                                    "action": "SWING_TIME_STOP_EXIT",
                                    "trade_id": trade.id,
                                    "ticket": pos.ticket,
                                    "symbol": sym,
                                    "reason": ts_reason,
                                    "current_r": round(current_r, 2),
                                })
                                continue
                        elif ts_action == "LOCK_050R":
                            lock_50_raw = entry_p + 0.50 * initial_sl_dist if is_buy else entry_p - 0.50 * initial_sl_dist
                            lock_50_sl = enforce_monotonic_sl(
                                trade.direction, cur_sl, lock_50_raw, cur_p, digits=digits
                            )
                            if lock_50_sl is not None:
                                r_l50 = mt5.order_send({
                                    "action": mt5.TRADE_ACTION_SLTP,
                                    "position": pos.ticket,
                                    "symbol": sym,
                                    "sl": lock_50_sl,
                                    "tp": cur_tp,
                                })
                                if r_l50 and r_l50.retcode == 10009:
                                    cur_sl = lock_50_sl
                                    pstate.current_sl = cur_sl
                                    pstate.be_locked = True
                                    self._hwm_cache[pos.ticket]["sl_floor_label"] = "+0.50R Swap Lock"
                                    modifications.append({
                                        "action": "HWM_RATCHET_LOCK",
                                        "tier_code": ts_reason,
                                        "sl_floor_label": "+0.50R Swap Lock",
                                        "trade_id": trade.id,
                                        "ticket": pos.ticket,
                                        "symbol": sym,
                                        "new_sl": lock_50_sl,
                                        "current_r": round(current_r, 2),
                                        "peak_r": round(peak_r, 2),
                                    })

                    # -------------------------------------------------------------
                    # SWING LADDER: bank a part at each swing target, stop one target behind
                    # (the last target is the broker TP)
                    # -------------------------------------------------------------
                    if pstate.targets:
                        while pstate.targets_hit < len(pstate.targets) - 1 and next_ladder_target_reached(pstate, cur_p):
                            leg = ladder_leg_lots(
                                pstate.initial_lots, pstate.lots, len(pstate.targets), float(vol_min), float(vol_step)
                            )
                            if leg > 0:
                                from backend.app.mt5_bridge.order_executor import select_filling_mode

                                leg_px = (tick.bid if is_buy else tick.ask) if tick else cur_p
                                leg_res = mt5.order_send({
                                    "action": mt5.TRADE_ACTION_DEAL,
                                    "position": pos.ticket,
                                    "symbol": sym,
                                    "volume": float(leg),
                                    "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
                                    "price": round(leg_px, digits),
                                    "deviation": 20,
                                    "magic": pos.magic,
                                    "type_filling": select_filling_mode(mt5, info),
                                    "comment": f"SWING_TARGET_{pstate.targets_hit + 1}",
                                })
                                if not (leg_res and leg_res.retcode == 10009):
                                    break  # broker refused: try the same target again next cycle
                                pstate.lots = round(pstate.lots - leg, 4)
                            pstate.targets_hit += 1
                            pstate.tp1_hit = True
                            pstate.be_locked = True
                            modifications.append({
                                "action": "SWING_TARGET_HIT",
                                "trade_id": trade.id,
                                "ticket": pos.ticket,
                                "symbol": sym,
                                "targets_hit": pstate.targets_hit,
                                "targets_total": len(pstate.targets),
                                "volume_closed": float(leg),
                                "remaining_volume": float(pstate.lots),
                                "current_r": round(current_r, 2),
                            })

                        if pstate.targets_hit > 0:
                            floor_sl = enforce_monotonic_sl(
                                trade.direction, cur_sl, ladder_floor_sl(pstate, cfg, spread_price), cur_p, digits=digits
                            )
                            trail_sl, _, _ = compute_next_sl_detail(
                                position_state=pstate,
                                bars=df_m15_closed,
                                params=cfg,
                                current_price=cur_p,
                                spread_price=spread_price,
                                digits=digits,
                            )
                            cands = [s for s in (floor_sl, trail_sl) if s is not None]
                            label = f"Target {pstate.targets_hit}/{len(pstate.targets)} hit"
                            self._hwm_cache[pos.ticket]["sl_floor_label"] = label
                            if cands:
                                best_sl = max(cands) if is_buy else min(cands)
                                sl_res = mt5.order_send({
                                    "action": mt5.TRADE_ACTION_SLTP,
                                    "position": pos.ticket,
                                    "symbol": sym,
                                    "sl": best_sl,
                                    "tp": cur_tp,
                                })
                                if sl_res and sl_res.retcode == 10009:
                                    pstate.current_sl = best_sl
                                    if cfg.trail_mode == "PARABOLIC_STEP":
                                        pstate.parabolic_sar = best_sl
                                    modifications.append({
                                        "action": "RUNNER_SWING_TRAIL",
                                        "tier_code": f"LADDER_T{pstate.targets_hit}",
                                        "trade_id": trade.id,
                                        "ticket": pos.ticket,
                                        "symbol": sym,
                                        "new_sl": best_sl,
                                        "current_r": round(current_r, 2),
                                    })
                        continue

                    # -------------------------------------------------------------
                    # TIER 4: Configurable Scale-Out at TP1 (0/50/70%) + Runner Trail
                    # -------------------------------------------------------------
                    if reached_tp1 and trade.status == "OPEN" and not pstate.tp1_hit:
                        pct = int(cfg.partial_pct_at_tp1)
                        is_micro = float(pos.volume) < (2.0 * float(vol_min))
                        if pct <= 0 or is_micro:
                            pstate.tp1_hit = True
                            pstate.be_locked = True
                            tp1_r = (abs(tp1_p - entry_p) / initial_sl_dist) if (tp1_p > 0 and initial_sl_dist > 0) else 1.5
                            lock_mult = 0.75 if tp1_r >= 1.0 else max(0.35 * tp1_r, 0.15)
                            lock_raw = entry_p + lock_mult * initial_sl_dist if is_buy else entry_p - lock_mult * initial_sl_dist
                            lock_sl = enforce_monotonic_sl(
                                trade.direction, cur_sl, lock_raw, cur_p, digits=digits
                            )
                            # Also check runner trail candidate immediately
                            runner_cand, _, _ = compute_next_sl_detail(
                                position_state=pstate,
                                bars=df_m15_closed,
                                params=cfg,
                                current_price=cur_p,
                                spread_price=spread_price,
                                digits=digits,
                            )
                            best_sl = lock_sl
                            if runner_cand is not None:
                                if best_sl is None or (is_buy and runner_cand > best_sl) or ((not is_buy) and runner_cand < best_sl):
                                    best_sl = runner_cand
                            if best_sl is not None:
                                sl_req = {
                                    "action": mt5.TRADE_ACTION_SLTP,
                                    "position": pos.ticket,
                                    "symbol": sym,
                                    "sl": best_sl,
                                    "tp": cur_tp,
                                }
                                res_lock = mt5.order_send(sl_req)
                                if res_lock and res_lock.retcode == 10009:
                                    cur_sl = best_sl
                                    pstate.current_sl = cur_sl
                                    if cfg.trail_mode == "PARABOLIC_STEP":
                                        pstate.parabolic_sar = cur_sl
                                    self._hwm_cache[pos.ticket]["sl_floor_label"] = "+0.75R Micro Lock"
                                    modifications.append({
                                        "action": "MICRO_LOT_PROFIT_LOCK",
                                        "trade_id": trade.id,
                                        "ticket": pos.ticket,
                                        "symbol": sym,
                                        "new_sl": best_sl,
                                        "current_r": round(current_r, 2),
                                    })
                                else:
                                    # Lock rejected by broker: retry next cycle instead of
                                    # silently treating the position as protected.
                                    pstate.tp1_hit = False
                                    pstate.be_locked = False
                        else:
                            target_close = round(round((float(pos.volume) * (pct / 100.0)) / vol_step) * vol_step, 4)
                            rem_vol = round(float(pos.volume) - target_close, 4)
                            if rem_vol < vol_min:
                                target_close = round(float(pos.volume) - vol_min, 4)

                            if target_close >= vol_min:
                                from backend.app.mt5_bridge.order_executor import select_filling_mode
                                filling = select_filling_mode(mt5, info)

                                close_action = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
                                close_price = (tick.bid if is_buy else tick.ask) if tick else cur_p

                                close_req = {
                                    "action": mt5.TRADE_ACTION_DEAL,
                                    "position": pos.ticket,
                                    "symbol": sym,
                                    "volume": float(target_close),
                                    "type": close_action,
                                    "price": round(close_price, digits),
                                    "deviation": 20,
                                    "magic": pos.magic,
                                    "type_filling": filling,
                                    "comment": f"PARTIAL_TP1_{pct}PCT",
                                }
                                c_res = mt5.order_send(close_req)
                                if c_res and c_res.retcode == 10009:
                                    pstate.tp1_hit = True
                                    pstate.be_locked = True
                                    pstate.lots = round(float(pos.volume) - target_close, 4)

                                    be_raw = (
                                        entry_p + spread_price + cfg.be_offset_r * initial_sl_dist
                                        if is_buy
                                        else entry_p - spread_price - cfg.be_offset_r * initial_sl_dist
                                    )
                                    be_sl = enforce_monotonic_sl(
                                        trade.direction, cur_sl, be_raw, cur_p, digits=digits
                                    )
                                    trail_sl = be_sl if be_sl is not None else cur_sl
                                    pstate.current_sl = trail_sl

                                    runner_sl, _, _ = compute_next_sl_detail(
                                        position_state=pstate,
                                        bars=df_m15_closed,
                                        params=cfg,
                                        current_price=cur_p,
                                        spread_price=spread_price,
                                        digits=digits,
                                    )
                                    if runner_sl is not None:
                                        trail_sl = runner_sl
                                        pstate.current_sl = trail_sl
                                        if cfg.trail_mode == "PARABOLIC_STEP":
                                            pstate.parabolic_sar = trail_sl

                                    if trail_sl != cur_sl:
                                        mt5.order_send({
                                            "action": mt5.TRADE_ACTION_SLTP,
                                            "position": pos.ticket,
                                            "symbol": sym,
                                            "sl": trail_sl,
                                            "tp": cur_tp,
                                        })
                                        cur_sl = trail_sl

                                    self._hwm_cache[pos.ticket]["sl_floor_label"] = f"{pct}% BANKED · TRAILING"
                                    modifications.append({
                                        "action": f"PARTIAL_SCALE_OUT_{pct}",
                                        "trade_id": trade.id,
                                        "ticket": pos.ticket,
                                        "symbol": sym,
                                        "volume_closed": float(target_close),
                                        "remaining_volume": float(round(float(pos.volume) - target_close, 4)),
                                        "trailed_sl": trail_sl,
                                        "current_r": round(current_r, 2),
                                    })

                    elif pstate.tp1_hit:
                        new_trail_sl, runner_tier, runner_label = compute_next_sl_detail(
                            position_state=pstate,
                            bars=df_m15_closed,
                            params=cfg,
                            current_price=cur_p,
                            spread_price=spread_price,
                            digits=digits,
                        )
                        if new_trail_sl is not None:
                            sl_req = {
                                "action": mt5.TRADE_ACTION_SLTP,
                                "position": pos.ticket,
                                "symbol": sym,
                                "sl": new_trail_sl,
                                "tp": cur_tp,
                            }
                            r_tr = mt5.order_send(sl_req)
                            if r_tr and r_tr.retcode == 10009:
                                cur_sl = new_trail_sl
                                pstate.current_sl = cur_sl
                                if cfg.trail_mode == "PARABOLIC_STEP":
                                    pstate.parabolic_sar = cur_sl
                                self._hwm_cache[pos.ticket]["sl_floor_label"] = runner_label
                                modifications.append({
                                    "action": "RUNNER_SWING_TRAIL",
                                    "tier_code": runner_tier,
                                    "trade_id": trade.id,
                                    "ticket": pos.ticket,
                                    "symbol": sym,
                                    "new_sl": new_trail_sl,
                                    "current_r": round(current_r, 2),
                                })

                return modifications

            actions_taken = await mt5_actor.run_position(_inspect_and_modify)

            if actions_taken:
                for act in actions_taken:
                    tid = act.get("trade_id")
                    t_row = db.query(TradeLedger).filter_by(id=tid).first()
                    if not t_row:
                        continue

                    if act["action"] == "UPDATE_HWM_PEAK":
                        t_row.peak_unrealized_r = Decimal(str(act["peak_r"]))
                        t_row.peak_unrealized_usd = Decimal(str(act["peak_usd"]))
                    elif act["action"] in ("AUTO_BREAKEVEN", "HWM_RATCHET_LOCK"):
                        t_row.sl = Decimal(str(act["new_sl"]))
                        if act.get("peak_r") is not None:
                            t_row.peak_unrealized_r = Decimal(str(act["peak_r"]))
                        msg = f"{act['sl_floor_label']} ({act['tier_code']}) for {act['symbol']} #{act['ticket']} at {act['new_sl']} (Peak +{act['peak_r']}R)"
                        logger.info(msg)
                        self._record_event({
                            "type": act["action"],
                            "symbol": act["symbol"],
                            "ticket": act["ticket"],
                            "message": msg,
                            "timestamp_ist": to_ist_str(now_utc()),
                        })
                        await manager.broadcast({
                            "type": "SL_MOVED_BREAKEVEN",
                            "trade_id": tid,
                            "symbol": act["symbol"],
                            "ticket": act["ticket"],
                            "new_sl": act["new_sl"],
                            "current_r": act["current_r"],
                            "tier_code": act["tier_code"],
                            "timestamp_ist": to_ist_str(now_utc()),
                        })
                        if act["action"] == "AUTO_BREAKEVEN":
                            try:
                                from backend.app.ai_brain.telegram_notifier import telegram_notifier
                                asyncio.create_task(
                                    telegram_notifier.notify_breakeven_locked(
                                        ticket=act["ticket"],
                                        symbol=act["symbol"],
                                        direction=t_row.direction,
                                        entry_price=float(t_row.entry_price),
                                        new_sl=float(act["new_sl"]),
                                        current_r=float(act.get("current_r", 0.6)),
                                        next_target=float(t_row.tp1 or t_row.tp2 or 0.0),
                                    )
                                )
                            except Exception:
                                pass
                    elif act["action"] == "MICRO_LOT_PROFIT_LOCK":
                        t_row.sl = Decimal(str(act["new_sl"]))
                    elif act["action"] == "RUNNER_SWING_TRAIL":
                        t_row.sl = Decimal(str(act["new_sl"]))
                    elif act["action"] in ("PARTIAL_SCALE_OUT_50", "PARTIAL_SCALE_OUT_60", "PARTIAL_SCALE_OUT_70"):
                        t_row.status = "PARTIAL_TP1"
                        t_row.lots = Decimal(str(act["remaining_volume"]))
                        t_row.sl = Decimal(str(act["trailed_sl"]))
                    elif act["action"] == "SWING_TARGET_HIT":
                        t_row.targets_hit = int(act["targets_hit"])
                        if act["volume_closed"] > 0:
                            t_row.status = "PARTIAL_TP1"
                            t_row.lots = Decimal(str(act["remaining_volume"]))
                        self._record_event({
                            "type": "SWING_TARGET_HIT",
                            "symbol": act["symbol"],
                            "ticket": act["ticket"],
                            "message": (
                                f"Swing target {act['targets_hit']}/{act['targets_total']} reached at "
                                f"+{act['current_r']}R, closed {act['volume_closed']:.2f} lots"
                            ),
                            "timestamp_ist": to_ist_str(now_utc()),
                        })
                    elif act["action"] == "SWING_TIME_STOP_EXIT":
                        self._record_event({
                            "type": "SWING_TIME_STOP_EXIT",
                            "symbol": act["symbol"],
                            "ticket": act["ticket"],
                            "message": f"{act['reason']} at {act['current_r']}R",
                            "timestamp_ist": to_ist_str(now_utc()),
                        })

                db.commit()

            return [a for a in actions_taken if a.get("action") != "UPDATE_HWM_PEAK"]
        except Exception as e:
            logger.debug(f"Position manager check note: {e}")
            return []
        finally:
            if close_db:
                db.close()

    async def evaluate_live_open_positions(self, db: Optional[Session] = None) -> List[Dict[str, Any]]:
        """
        Dedicated 10-second live position monitor for:
        1. Adverse Move Protection (<= -0.55R + confirmed opposing BOS + momentum -> tighten SL / ADVERSE_STRUCTURE_CUT)
        2. Profitable Trade Reversal Exit (>= +0.55R or peak >= +0.75R + MSS/Sweep -> Gemini review -> REVERSAL_PROTECT_EXIT or tight SL).
        Never fires REVERSAL_PROTECT_EXIT below +0.50R unless Tier-1 news is within 10 minutes.
        """
        import MetaTrader5 as mt5
        from backend.app.ai_brain.gemini_supervisor import gemini_supervisor
        from backend.app.ai_brain.news_guard import news_guard

        if not mt5_connector.is_connected:
            return []

        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        events: List[Dict[str, Any]] = []
        try:
            if not self._hwm_cache:
                self.hydrate_hwm_from_db(db=db)

            open_trades = (
                db.query(TradeLedger)
                .filter(TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]))
                .all()
            )
            if not open_trades:
                return []

            def _scan_mt5_bars():
                if not mt5.terminal_info():
                    return []
                live_pos = mt5.positions_get()
                if not live_pos:
                    return []
                pos_map = {p.ticket: p for p in live_pos}
                candidates = []
                for trade in open_trades:
                    pos = pos_map.get(trade.position_id)
                    if not pos:
                        continue
                    if trade.exit_profile_json:
                        continue  # Strategy Lab trade: exits stay exactly as backtested
                    initial_sl = float(trade.initial_sl or trade.sl or 0.0)
                    entry_p = float(pos.price_open)
                    cur_p = float(pos.price_current)
                    sl_dist = abs(entry_p - initial_sl) if initial_sl > 0 else 0.0
                    if sl_dist <= 0:
                        continue
                    is_buy = trade.direction == "BUY"
                    cur_r = ((cur_p - entry_p) if is_buy else (entry_p - cur_p)) / sl_dist
                    peak_r = max(float(trade.peak_unrealized_r or 0.0), cur_r)

                    tf_const = mt5.TIMEFRAME_H1 if trade.mode == "SWING" else mt5.TIMEFRAME_M5
                    rates = mt5.copy_rates_from_pos(pos.symbol, tf_const, 0, 40)
                    if rates is None or len(rates) < 20:
                        continue
                    df_bars = pd.DataFrame(rates)
                    info = mt5.symbol_info(pos.symbol)
                    digits = getattr(info, "digits", 2)
                    candidates.append({
                        "trade_id": trade.id,
                        "ticket": pos.ticket,
                        "symbol": pos.symbol,
                        "direction": trade.direction,
                        "volume": float(pos.volume),
                        "entry_p": entry_p,
                        "cur_p": cur_p,
                        "cur_sl": float(pos.sl),
                        "cur_tp": float(pos.tp),
                        "tp1": float(trade.tp1 or 0.0),
                        "current_r": cur_r,
                        "peak_r": peak_r,
                        "digits": digits,
                        "magic": pos.magic,
                        "df": df_bars,
                    })
                return candidates

            candidates = await mt5_actor.run_quote(_scan_mt5_bars)
            if not candidates:
                return []

            for c in candidates:
                df_bars = c["df"]
                atr_series = calc_atr(df_bars.iloc[:-1], 14)
                atr_val = float(atr_series.iloc[-1]) if len(atr_series) > 0 and not pd.isna(atr_series.iloc[-1]) else 0.0

                # Check Tier-1 news within 10 minutes
                news_res = news_guard.check_blackout(c["symbol"])
                has_news_10m = bool(news_res and getattr(news_res, "is_blackout", False))

                # 1. Adverse Move Protection (current_r <= -0.55R)
                if c["current_r"] <= -0.55:
                    adv = detect_adverse_bos_momentum(df_bars, c["direction"], exclude_forming=True)
                    if adv["detected"]:
                        is_buy = c["direction"] == "BUY"
                        new_sl = round(
                            (adv["bar_low"] - 0.10 * atr_val) if is_buy else (adv["bar_high"] + 0.10 * atr_val),
                            c["digits"],
                        )
                        should_cut = c["current_r"] <= -0.60
                        await self._execute_live_protection_action(
                            ticket=c["ticket"],
                            symbol=c["symbol"],
                            direction=c["direction"],
                            volume=c["volume"],
                            magic=c["magic"],
                            digits=c["digits"],
                            close_now=should_cut,
                            new_sl=new_sl,
                            cur_tp=c["cur_tp"],
                            comment="ADVERSE_STRUCTURE_CUT",
                        )
                        evt = {
                            "type": "ADVERSE_STRUCTURE_CUT" if should_cut else "ADVERSE_SL_TIGHTEN",
                            "symbol": c["symbol"],
                            "ticket": c["ticket"],
                            "message": f"Adverse BOS at {c['current_r']:.2f}R: {adv['reason']}",
                            "timestamp_ist": to_ist_str(now_utc()),
                        }
                        self._record_event(evt)
                        events.append(evt)
                        continue

                # 2. Profitable Trade Reversal Exit (Never below +0.50R unless Tier-1 news)
                if c["current_r"] >= 0.55 or (c["peak_r"] >= 0.75 and c["current_r"] >= 0.50) or (has_news_10m and c["current_r"] >= 0.15):
                    rev = detect_profitable_reversal_signal(
                        df_bars,
                        direction=c["direction"],
                        entry_p=c["entry_p"],
                        cur_p=c["cur_p"],
                        tp1_p=c["tp1"],
                        exclude_forming=True,
                    )
                    if rev["triggered"]:
                        if c["ticket"] in self._hwm_cache:
                            self._hwm_cache[c["ticket"]]["reversal_watch"] = "Reversal Warning"
                        review = await gemini_supervisor.review_open_position_reversal(
                            symbol=c["symbol"],
                            direction=c["direction"],
                            current_r=c["current_r"],
                            peak_r=c["peak_r"],
                            reversal_reason=rev["reason"],
                            last_bar_high=rev["bar_high"],
                            last_bar_low=rev["bar_low"],
                            atr_val=atr_val,
                            digits=c["digits"],
                            db=db,
                        )
                        close_now = review["decision"] == "CLOSE_PROFIT_NOW" and (c["current_r"] >= 0.50 or has_news_10m)
                        await self._execute_live_protection_action(
                            ticket=c["ticket"],
                            symbol=c["symbol"],
                            direction=c["direction"],
                            volume=c["volume"],
                            magic=c["magic"],
                            digits=c["digits"],
                            close_now=close_now,
                            new_sl=review["tight_sl"],
                            cur_tp=c["cur_tp"],
                            comment="REVERSAL_PROTECT_EXIT",
                        )
                        evt = {
                            "type": "REVERSAL_PROTECT_EXIT" if close_now else "REVERSAL_TIGHTEN_SL",
                            "symbol": c["symbol"],
                            "ticket": c["ticket"],
                            "message": f"{review['decision']} at +{c['current_r']:.2f}R: {review['reason']}",
                            "timestamp_ist": to_ist_str(now_utc()),
                        }
                        self._record_event(evt)
                        events.append(evt)

            return events
        except Exception as e:
            logger.debug(f"evaluate_live_open_positions note: {e}")
            return []
        finally:
            if close_db:
                db.close()

    @staticmethod
    async def _execute_live_protection_action(
        ticket: int,
        symbol: str,
        direction: str,
        volume: float,
        magic: int,
        digits: int,
        close_now: bool,
        new_sl: float,
        cur_tp: float,
        comment: str,
    ) -> None:
        import MetaTrader5 as mt5

        def _send():
            if not mt5.terminal_info():
                return
            sl_to_send = new_sl
            if not close_now:
                # Single-source monotonic SL invariant (never loosen, never cross price)
                positions = mt5.positions_get(ticket=ticket)
                if not positions:
                    return
                pos = positions[0]
                cur_sl = float(pos.sl or 0.0)
                cur_px = float(pos.price_current or 0.0)
                validated_sl = enforce_monotonic_sl(
                    direction=direction,
                    current_sl=cur_sl,
                    candidate_sl=new_sl,
                    current_price=cur_px,
                    digits=digits,
                )
                if validated_sl is None:
                    return
                sl_to_send = validated_sl
            if close_now:
                tick = mt5.symbol_info_tick(symbol)
                info = mt5.symbol_info(symbol)
                is_buy = direction.upper() == "BUY"
                price = (tick.bid if is_buy else tick.ask) if tick else 0.0
                from backend.app.mt5_bridge.order_executor import select_filling_mode
                filling = select_filling_mode(mt5, info)
                mt5.order_send({
                    "action": mt5.TRADE_ACTION_DEAL,
                    "position": ticket,
                    "symbol": symbol,
                    "volume": float(volume),
                    "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
                    "price": round(price, digits),
                    "deviation": 20,
                    "magic": magic,
                    "type_filling": filling,
                    "comment": comment,
                })
            else:
                mt5.order_send({
                    "action": mt5.TRADE_ACTION_SLTP,
                    "position": ticket,
                    "symbol": symbol,
                    "sl": sl_to_send,
                    "tp": cur_tp,
                })

        await mt5_actor.run_position(_send)

    async def _position_management_loop(self) -> None:
        """Loop running HWM ratchet & live reversal monitor every 10 seconds."""
        logger.info("Active position protection & live reversal monitor started (10s cadence).")
        while self._running:
            try:
                await self.manage_active_positions()
                await self.evaluate_live_open_positions()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in position management loop: {e}")

            await asyncio.sleep(10.0)

    def start(self) -> None:
        """Start background protection loop."""
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._position_management_loop())

    def stop(self) -> None:
        """Stop background protection loop."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info("Active position protection loop stopped.")


position_manager = PositionManager()
