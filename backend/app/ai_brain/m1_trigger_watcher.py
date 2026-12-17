"""Stage B Deterministic M1 Trigger Watcher (Phase 1.3).

ZERO Gemini LLM calls occur in this module.
Runs on every newly closed M1 candle (~60s cadence) strictly for symbols with an ARMED TradePlan:
1. Checks TTL expiry -> EXPIRED.
2. Checks news blackout -> INVALIDATED.
3. Checks HTF bias flip -> INVALIDATED.
4. Checks closed-candle invalidation level breach -> INVALIDATED.
5. Checks live spread <= max_spread_points.
6. Checks price inside plan zone [zone_low, zone_high] AND deterministic M1 trigger
   (M1_SWEEP_DISPLACEMENT, M1_CHOCH, or M1_ANY) on closed M1 candles.
7. On TRIGGER, recomputes live M15 targets and invokes scheduler.validate_and_dispatch().
"""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import logging
import time
from typing import Any, Callable, Dict, List, Optional
import pandas as pd
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.db.models import AppSettings, TradePlan, TradingPairBot
from backend.app.db.session import SessionLocal
from backend.app.strategy_lab.indicators import detect_liquidity_sweep

logger = logging.getLogger(__name__)

_HTF_TTL_SEC = 300.0  # live HTF consensus refresh interval per symbol (limits MT5 history calls)


def evaluate_m1_trigger(
    plan: Any,
    df_m1: Optional[pd.DataFrame],
    current_spread_points: int,
    max_spread_points: int,
    news_blackout_active: bool = False,
    current_htf_bias: Optional[str] = None,
    now_dt: Optional[datetime] = None,
    exclude_forming: bool = True,
) -> Dict[str, Any]:
    """
    Pure deterministic M1 trigger & invalidation evaluator.
    Zero LLM calls, zero side effects. Reusable in both live watcher and PIPELINE_REPLAY backtests.
    """
    now = now_dt or now_utc()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    # 1. TTL Expiry Check
    exp = getattr(plan, "expires_at_utc", None)
    if exp is not None:
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if now > exp:
            return {"action": "EXPIRED", "reason": "Plan TTL expired before M1 trigger fired."}

    # 2. News Blackout Invalidation
    if news_blackout_active:
        return {"action": "INVALIDATED", "reason": "Tier-1 macro news blackout started."}

    direction = str(getattr(plan, "direction", "BUY")).upper()
    is_buy = direction == "BUY"
    arch = str(getattr(plan, "setup_archetype", "NONE") or "NONE").upper()

    # 3. HTF Bias Flip Invalidation
    if current_htf_bias:
        bias_u = current_htf_bias.upper()
        if is_buy and bias_u in ("BEARISH", "ONLY_SELL"):
            return {"action": "INVALIDATED", "reason": f"HTF bias flipped to {bias_u} against BUY plan."}
        if (not is_buy) and bias_u in ("BULLISH", "ONLY_BUY"):
            return {"action": "INVALIDATED", "reason": f"HTF bias flipped to {bias_u} against SELL plan."}
        if bias_u in ("NEUTRAL", "NEUTRAL_WAIT") and arch != "RANGE_EXTREME_FADE":
            plan_mode_u = str(getattr(plan, "mode", "SCALP") or "SCALP").upper()
            if plan_mode_u != "SWING":
                return {"action": "INVALIDATED", "reason": f"HTF bias degraded to {bias_u}."}
            # SWING allowed on HTF NEUTRAL (not opposing) at 50% risk if M15 structure + trigger pass (HTF_NEUTRAL_HALF)

    if df_m1 is None or len(df_m1) < 12:
        return {"action": "WAIT", "reason": "Insufficient M1 bars (<12)."}

    bars = df_m1.iloc[:-1].copy() if (exclude_forming and len(df_m1) > 12) else df_m1.copy()
    last = bars.iloc[-1]
    o = float(last["open"])
    h = float(last["high"])
    l = float(last["low"])
    c = float(last["close"])
    bar_time = last["time"] if "time" in bars.columns else None

    zone_low = float(getattr(plan, "zone_low", 0.0))
    zone_high = float(getattr(plan, "zone_high", 0.0))
    inval = float(getattr(plan, "invalidation_price", 0.0))

    # 4. Invalidation Level Check (closed M1 candle beyond invalidation)
    if inval > 0:
        if is_buy and c < inval:
            return {
                "action": "INVALIDATED",
                "reason": f"Closed M1 candle ({c}) breached BUY invalidation ({inval}).",
                "bar_time": bar_time,
            }
        if (not is_buy) and c > inval:
            return {
                "action": "INVALIDATED",
                "reason": f"Closed M1 candle ({c}) breached SELL invalidation ({inval}).",
                "bar_time": bar_time,
            }

    # 5. Spread Guard
    if max_spread_points > 0 and current_spread_points > max_spread_points:
        return {
            "action": "WAIT",
            "reason": f"Spread {current_spread_points} pts > max {max_spread_points} pts.",
            "bar_time": bar_time,
        }

    # 6. Zone Interaction Check: recent 3 M1 bars touched/entered [zone_low, zone_high]
    recent3 = bars.tail(3)
    touched_zone = False
    for _, r in recent3.iterrows():
        rh = float(r["high"])
        rl = float(r["low"])
        if rh >= zone_low and rl <= zone_high:
            touched_zone = True
            break

    if not touched_zone:
        return {
            "action": "WAIT",
            "reason": f"Price not inside plan zone [{zone_low}, {zone_high}].",
            "bar_time": bar_time,
        }

    # 7. M1 Deterministic Trigger Pattern Check
    trig_type = str(getattr(plan, "required_trigger_type", "M1_ANY") or "M1_ANY").upper()
    rng = max(1e-9, h - l)
    body_pct = abs(c - o) / rng
    dir_close_ok = (c > o) if is_buy else (c < o)

    # (a) M1 Sweep + Close Back Inside + Displacement / Rejection
    sweeps = detect_liquidity_sweep(bars, lookback=min(10, max(5, len(bars) - 2)))
    recent_sweeps = sweeps.tail(3).tolist()
    has_sweep = (1 in recent_sweeps) if is_buy else (-1 in recent_sweeps)
    wick_pct = ((min(o, c) - l) / rng) if is_buy else ((h - max(o, c)) / rng)
    sweep_disp_ok = bool(has_sweep and dir_close_ok and (body_pct >= 0.55 or wick_pct >= 0.50))

    # (b) M1 CHOCH: close breaks prior 5-bar micro-swing high (BUY) or low (SELL) with directional body
    prior5 = bars.iloc[-6:-1]
    if is_buy:
        micro_level = float(prior5["high"].max())
        choch_ok = bool(c > micro_level and dir_close_ok and body_pct >= 0.50)
    else:
        micro_level = float(prior5["low"].min())
        choch_ok = bool(c < micro_level and dir_close_ok and body_pct >= 0.50)

    diagnostics = {
        "in_zone": True,
        "close": round(c, 6),
        "zone_low": round(zone_low, 6),
        "zone_high": round(zone_high, 6),
        "trig_type": trig_type,
        "dir_close_ok": bool(dir_close_ok),
        "body_pct": round(body_pct, 3),
        "body_thresh_sweep": 0.55,
        "body_thresh_choch": 0.50,
        "wick_pct": round(wick_pct, 3),
        "wick_thresh": 0.50,
        "has_sweep": bool(has_sweep),
        "sweep_disp_ok": bool(sweep_disp_ok),
        "micro_level": round(micro_level, 6),
        "choch_ok": bool(choch_ok),
        "spread": int(current_spread_points),
        "max_spread": int(max_spread_points),
    }

    fired = False
    matched_label = ""
    if trig_type == "M1_SWEEP_DISPLACEMENT":
        fired = sweep_disp_ok
        matched_label = "M1_SWEEP_DISPLACEMENT"
    elif trig_type == "M1_CHOCH":
        fired = choch_ok
        matched_label = "M1_CHOCH"
    else:
        fired = sweep_disp_ok or choch_ok
        matched_label = "M1_SWEEP_DISPLACEMENT" if sweep_disp_ok else ("M1_CHOCH" if choch_ok else "")

    if not fired:
        return {
            "action": "WAIT",
            "reason": f"In zone [{zone_low}, {zone_high}], waiting for {trig_type} on M1 close.",
            "bar_time": bar_time,
            "diagnostics": diagnostics,
        }

    return {
        "action": "TRIGGER",
        "matched_trigger": matched_label,
        "trigger_price": c,
        "bar_time": bar_time,
        "reason": f"{matched_label} confirmed on closed M1 bar at {c}.",
        "diagnostics": diagnostics,
    }


class M1TriggerWatcher:
    """Background deterministic M1 candle-close watcher for ARMED TradePlans (zero LLM calls)."""

    def __init__(self, session_factory: Optional[Callable[[], Session]] = None):
        self.session_factory = session_factory or SessionLocal
        self._running: bool = False
        self._task: Optional[asyncio.Task] = None
        self._last_m1_bar_time: Dict[str, Any] = {}
        # symbol -> (monotonic_ts, consensus). HTF bias is re-evaluated at most every _HTF_TTL_SEC.
        self._htf_cache: Dict[str, Any] = {}

    def start(self) -> None:
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._watch_loop())
            logger.info("M1 Trigger Watcher started (60s deterministic M1 close cadence, zero LLM calls).")

    def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info("M1 Trigger Watcher stopped.")

    async def _watch_loop(self) -> None:
        while self._running:
            try:
                with self.session_factory() as db:
                    st = db.query(AppSettings).filter_by(id=1).first()
                    if not st or st.execution_mode != "HALTED":
                        await self.check_armed_plans(db=db)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"M1 Trigger Watcher tick note: {e}")
            # Wake ~2s after each M1 close so a trigger candle is acted on immediately,
            # instead of drifting up to 60s behind it.
            await asyncio.sleep(max(1.0, 62.0 - (time.time() % 60.0)))

    async def check_armed_plans(
        self,
        db: Session,
        custom_dfs_by_symbol: Optional[Dict[str, Dict[str, pd.DataFrame]]] = None,
        now_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """
        Inspect all ARMED TradePlans deterministically on closed M1 candles.
        NEVER invokes GeminiSupervisor.
        """
        from backend.app.ai_brain.market_packet import market_packet_compiler
        from backend.app.ai_brain.news_guard import news_guard
        from backend.app.ai_brain.swing_structure_engine import (
            compute_htf_bias_consensus,
            compute_short_horizon_targets,
        )
        from backend.app.ai_brain.scheduler import scheduler

        armed = db.query(TradePlan).filter_by(status="ARMED").all()
        if not armed:
            return []

        now = now_dt or now_utc()
        outcomes: List[Dict[str, Any]] = []

        for plan in armed:
            sym = plan.symbol
            pair = db.query(TradingPairBot).filter(
                (TradingPairBot.symbol == sym) | (TradingPairBot.symbol == f"{sym}#")
            ).first()
            if pair is not None and (not pair.enabled or (not pair.scalp_enabled and not pair.swing_enabled)):
                plan.status = "CANCELLED"
                plan.invalidation_reason = f"Pair {sym} disabled (enabled={pair.enabled}, scalp={pair.scalp_enabled}, swing={pair.swing_enabled})."
                db.commit()
                outcomes.append({"plan_id": plan.id, "symbol": sym, "status": "CANCELLED", "reason": plan.invalidation_reason})
                continue
            max_sp = pair.max_spread_points if pair else 80

            sym_dfs = (custom_dfs_by_symbol or {}).get(sym) or {}
            df_m1 = sym_dfs.get("M1")
            if df_m1 is None:
                df_m1 = await market_packet_compiler.fetch_timeframe_bars(sym, "M1", count=60)

            # Enforce M1 candle-close deduplication gate
            # [FIX] Keyed per PLAN (was per symbol): with a SCALP and a SWING plan armed on the same symbol,
            # the first plan marked the bar as seen and the second plan was silently never evaluated.
            dedupe_key = (sym, getattr(plan, "id", None))
            if df_m1 is not None and len(df_m1) >= 2 and "time" in df_m1.columns:
                closed_m1_time = df_m1.iloc[-2]["time"]
                if self._last_m1_bar_time.get(dedupe_key) == closed_m1_time and custom_dfs_by_symbol is None:
                    continue

            # Live spread
            if custom_dfs_by_symbol is not None and df_m1 is not None and len(df_m1) > 0:
                cur_sp = int(df_m1.iloc[-1].get("spread", 10))
                bid = float(df_m1.iloc[-1]["close"])
                ask = bid
            else:
                bid, ask, cur_sp = await market_packet_compiler.fetch_live_tick(sym)

            # News blackout check
            news_res = news_guard.check_blackout(sym, current_time_utc=now)
            news_active = bool(news_res and news_res.is_blackout)

            # Optional HTF bias flip check if HTF bars provided
            cur_htf_bias = None
            if sym_dfs.get("H4") is not None and sym_dfs.get("H1") is not None:
                cons = compute_htf_bias_consensus(
                    df_h4=sym_dfs.get("H4"),
                    df_h2=sym_dfs.get("H2"),
                    df_h1=sym_dfs.get("H1"),
                    exclude_forming=True,
                    symbol=sym,
                )
                cur_htf_bias = cons["consensus"]
            elif custom_dfs_by_symbol is None:
                # LIVE: re-evaluate H4/H2/H1 consensus (cached) so a bias flip really invalidates the plan.
                cached = self._htf_cache.get(sym)
                if cached and (time.monotonic() - cached[0]) < _HTF_TTL_SEC:
                    cur_htf_bias = cached[1]
                else:
                    try:
                        live_h4 = await market_packet_compiler.fetch_timeframe_bars(sym, "H4")
                        live_h2 = await market_packet_compiler.fetch_timeframe_bars(sym, "H2")
                        live_h1 = await market_packet_compiler.fetch_timeframe_bars(sym, "H1")
                        if live_h4 is not None and live_h1 is not None:
                            cons = compute_htf_bias_consensus(
                                df_h4=live_h4, df_h2=live_h2, df_h1=live_h1,
                                exclude_forming=True, symbol=sym,
                            )
                            cur_htf_bias = cons["consensus"]
                            self._htf_cache[sym] = (time.monotonic(), cur_htf_bias)
                    except Exception as htf_err:
                        logger.warning(f"[{sym}] Live HTF re-check failed ({type(htf_err).__name__}); plan kept unchanged this tick.")

            ev = evaluate_m1_trigger(
                plan=plan,
                df_m1=df_m1,
                current_spread_points=cur_sp,
                max_spread_points=max_sp,
                news_blackout_active=news_active,
                current_htf_bias=cur_htf_bias,
                now_dt=now,
                exclude_forming=True,
            )

            if df_m1 is not None and len(df_m1) >= 2 and "time" in df_m1.columns:
                self._last_m1_bar_time[dedupe_key] = df_m1.iloc[-2]["time"]

            action = ev["action"]
            _diag = ev.get("diagnostics")
            if _diag and _diag.get("in_zone") and action == "WAIT":
                logger.info(
                    f"[M1_ZONE_FUNNEL] Plan #{plan.id} {sym} {plan.mode} {plan.direction} bar={ev.get('bar_time')} "
                    f"close={_diag['close']} dir_ok={_diag['dir_close_ok']} "
                    f"body={_diag['body_pct']:.2f}>=0.50/0.55 wick={_diag['wick_pct']:.2f}>=0.50 "
                    f"sweep={_diag['has_sweep']} choch={_diag['choch_ok']}(lvl={_diag['micro_level']}) "
                    f"sp={_diag['spread']}/{_diag['max_spread']} dispatch_called=False"
                )
            if action == "EXPIRED":
                plan.status = "EXPIRED"
                plan.invalidation_reason = ev["reason"]
                db.commit()
                outcomes.append({"plan_id": plan.id, "symbol": sym, "status": "EXPIRED", "reason": ev["reason"]})
            elif action == "INVALIDATED":
                plan.status = "INVALIDATED"
                plan.invalidation_reason = ev["reason"]
                db.commit()
                outcomes.append({"plan_id": plan.id, "symbol": sym, "status": "INVALIDATED", "reason": ev["reason"]})
            elif action == "TRIGGER":
                # Recompute live M15 + H1/H4 targets at trigger price (H1/H4 required for SWING & runner TP2)
                df_m15 = sym_dfs.get("M15")
                if df_m15 is None:
                    df_m15 = await market_packet_compiler.fetch_timeframe_bars(sym, "M15", count=120)
                df_h1 = None
                df_h4 = None
                if (plan.mode or "SCALP").upper() == "SWING":
                    df_h1 = sym_dfs.get("H1")
                    if df_h1 is None:
                        df_h1 = await market_packet_compiler.fetch_timeframe_bars(sym, "H1", count=120)
                    df_h4 = sym_dfs.get("H4")
                    if df_h4 is None:
                        df_h4 = await market_packet_compiler.fetch_timeframe_bars(sym, "H4", count=80)
                df_d1 = sym_dfs.get("D1")
                if df_d1 is None:
                    df_d1 = await market_packet_compiler.fetch_timeframe_bars(sym, "D1", count=30)
                entry_p = float(ev.get("trigger_price") or bid or float(plan.zone_high))
                if ask > bid > 0:
                    trig_spread_price = float(ask - bid)
                else:
                    from backend.app.core.instruments import get_symbol_spec as _spec_for_spread
                    _sp_spec = _spec_for_spread(sym)
                    trig_spread_price = float(cur_sp) * float(getattr(_sp_spec, "tick_size", 0.0) or 0.0)
                st = db.query(AppSettings).filter_by(id=1).first()
                cap_n = float(getattr(st, "m15_tp2_atr_cap_mult", 6.0) or 6.0) if st else 6.0
                # [FIX] Use the operator's configured SL mode on this route too (was always the default
                # M15_STRUCTURE here, while the live scan honoured sl_mode_scalp / sl_mode_swing).
                _plan_mode_u = (plan.mode or "SCALP").upper()
                _sl_mode = (
                    getattr(st, "sl_mode_scalp", "M15_STRUCTURE") if _plan_mode_u == "SCALP"
                    else getattr(st, "sl_mode_swing", "M15_STRUCTURE")
                ) if st else "M15_STRUCTURE"
                sh = compute_short_horizon_targets(
                    symbol=sym,
                    direction=plan.direction,
                    entry=entry_p,
                    mode=plan.mode,
                    df_m15=df_m15,
                    df_m1=df_m1,
                    df_d1=df_d1,
                    df_h1=df_h1,
                    df_h4=df_h4,
                    exclude_forming=True,
                    spread_price=trig_spread_price,
                    max_atr_mult_n=cap_n,
                    sl_mode=_sl_mode or "M15_STRUCTURE",
                )
                if not sh.get("valid_target", True):
                    logger.info(
                        f"[M1_ZONE_FUNNEL] Plan #{plan.id} {sym} {plan.mode} {plan.direction} "
                        f"TRIGGERED_BUT_INVALID_TARGET dispatch_called=False reason={sh.get('rejection_reason')}"
                    )
                    plan.status = "INVALIDATED"
                    plan.invalidation_reason = sh.get("rejection_reason") or "M15 target R:R invalidated at trigger."
                    db.commit()
                    outcomes.append({"plan_id": plan.id, "symbol": sym, "status": "INVALIDATED", "reason": plan.invalidation_reason})
                    continue

                plan.status = "TRIGGERED"
                plan.triggered_at_utc = now
                plan.candidate_sl = Decimal(str(sh["candidate_sl"]))
                plan.candidate_tp1 = Decimal(str(sh["candidate_tp1"]))
                plan.candidate_tp2 = Decimal(str(sh["candidate_tp2"]))
                db.commit()

                # Dispatch through full deterministic gate chain (zero Gemini calls)
                disp_res = await scheduler.validate_and_dispatch_plan(
                    plan=plan,
                    entry_price=entry_p,
                    sl=float(sh["candidate_sl"]),
                    tp1=float(sh["candidate_tp1"]),
                    tp2=float(sh["candidate_tp2"]),
                    spread_points=cur_sp,
                    m15_atr_14=float(sh.get("m15_atr_14", 0.0)),
                    htf_bias_consensus=cur_htf_bias or plan.htf_bias_consensus,
                    db=db,
                    target_meta=sh,
                )
                logger.info(
                    f"[M1_DISPATCH] Plan #{plan.id} {sym} {plan.mode} {plan.direction} -> "
                    f"status={disp_res.get('status') if isinstance(disp_res, dict) else disp_res}"
                )
                if (
                    isinstance(disp_res, dict)
                    and not disp_res.get("dispatched")
                    and disp_res.get("status") not in ("PLANNED", "STAGED", "COPILOT_STAGED")
                ):
                    plan.status = "DISPATCH_BLOCKED"
                    plan.invalidation_reason = str(
                        disp_res.get("reason") or disp_res.get("status") or "DISPATCH_BLOCKED"
                    )[:500]
                    db.commit()
                outcomes.append({
                    "plan_id": plan.id,
                    "symbol": sym,
                    "status": "TRIGGERED",
                    "dispatch_status": plan.status,
                    "dispatch_result": disp_res,
                })
            else:
                outcomes.append({"plan_id": plan.id, "symbol": sym, "status": "ARMED", "reason": ev["reason"]})

        return outcomes


m1_trigger_watcher = M1TriggerWatcher()
