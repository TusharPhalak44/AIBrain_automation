"""Live Interval Execution Scheduler, Risk Routing & Telegram Dispatcher.

Coordinates:
1. Live per-pair countdown scheduler respecting individual & global scan intervals.
2. 1-second WebSocket broadcast of countdowns, live status, and trade events.
3. Execution Mode Routing (AUTO, COPILOT, MONITOR, HALTED).
4. Deterministic Risk Engine gating (lot sizing, margin ceiling, DD locks, zero-naked-trade).
5. Live order dispatch via mt5_actor (Magic 1001 for Scalp, 2001 for Swing).
6. Telegram card alerts for approved setups and trade executions.
"""

import asyncio
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from sqlalchemy.orm import Session

from backend.app.core.account_state import account_state_service
from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.core.instruments import (
    get_atr_fallback,
    get_point_size,
    infer_session_display_name,
    infer_session_tag,
    is_symbol_trading_open,
)
from backend.app.core.risk_engine import risk_engine
from backend.app.db.session import SessionLocal
from backend.app.db.models import (
    AppSettings,
    MT5AccountProfile,
    TradingPairBot,
    TradeLedger,
    TradePlan,
    GeminiAnalysisReport,
    SystemHealthEvent,
)
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.mt5_bridge.mt5_actor import mt5_actor
from backend.app.mt5_bridge.order_executor import (
    _LIMIT_TTL_MIN_SCALP,
    _LIMIT_TTL_MIN_SWING,
    order_executor,
)
from backend.app.mt5_bridge.deal_reconciler import reconcile_open_trades_with_mt5
from backend.app.ai_brain.gate_chain import GateCapabilities, TradeCandidate, gate_chain
from backend.app.ai_brain.portfolio_risk import (
    FX_CURRENCIES,
    check_portfolio_overlap,
    decompose_fx_symbol,
)
from backend.app.ai_brain.position_manager import position_manager
from backend.app.ai_brain.strategy_arbiter import (
    ArbiterDecision,
    SignalCandidate,
    strategy_arbiter,
)
from backend.app.telegram_reports.telegram_bot import telegram_service
from backend.app.api.websocket import manager
from backend.app.ai_brain.market_packet import market_packet_compiler, MarketPacket
from backend.app.ai_brain.gemini_supervisor import gemini_supervisor
from backend.app.ai_brain.cache_manager import cache_manager
from backend.app.core.risk_governor import risk_governor

logger = logging.getLogger(__name__)

# Correlation Buckets (FX_CURRENCIES & decompose_fx_symbol imported from portfolio_risk SSOT)
# A Gemini WAIT may arm an M1 plan only at or above this confidence.
MIN_WAIT_RADAR_CONFIDENCE = 0.50

CRUDE_SYMBOLS = {"OILCASH", "BRENTCASH"}
METALS_SYMBOLS = {"GOLD", "SILVER", "XAUUSD", "XAGUSD"}
CRYPTO_SYMBOLS = {"BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD"}


class LiveIntervalScheduler:
    """Manages autonomous interval scanning, countdowns, and execution mode routing."""

    def __init__(self, session_factory=None):
        self.session_factory = session_factory or SessionLocal
        self._running: bool = False
        self._loop_task: Optional[asyncio.Task] = None
        self._broadcast_task: Optional[asyncio.Task] = None

        # Per-pair scheduler tracking state
        # symbol -> {"next_scan_utc": datetime, "interval_sec": int, "last_scan_ist": str, "status": str}
        self.pair_schedules: Dict[str, Dict[str, Any]] = {}

        # Candle-close gate tracking: (base_sym, mode, execution_tf) -> last_scanned_candle_time
        self._last_scanned_candle_time: Dict[Tuple[str, str, str], Any] = {}

        # Daily Drawdown Circuit Breaker state
        self.circuit_breaker_tripped: bool = False
        self.circuit_breaker_until_utc: Optional[datetime] = None
        self.circuit_breaker_reason: Optional[str] = None
        self.circuit_breaker_code: Optional[str] = None
        self.circuit_breaker_tripped_at_utc: Optional[datetime] = None

        # Phase 6.2 Kill Switch disconnect tracker & Phase 6.4 Gemini call control
        self._mt5_disconnect_since_utc: Optional[datetime] = None
        self._stage_a_plan_cache: Dict[Tuple[str, str], int] = {}
        self._last_scan_price_state: Dict[str, Tuple[float, Any]] = {}
        self._gemini_counters: Dict[str, int] = {
            "total_calls": 0,
            "skipped_cache": 0,
            "skipped_neutral_htf": 0,
            "skipped_pre_gates": 0,
            "skipped_low_delta": 0,
            "skipped_budget": 0,
            "screen_calls": 0,
            "skipped_screen_no_setup": 0,
            "decision_calls": 0,
        }
        # Phase 2.3 Per-symbol asyncio locks keyed by (event_loop_id, base_sym) to prevent TOCTOU races
        self._symbol_locks: Dict[Tuple[int, str], asyncio.Lock] = {}
        # [FIX] Strong references to in-flight background scan tasks (asyncio only keeps weak refs,
        # so un-referenced tasks can be garbage-collected mid-run) + overlap guard per symbol.
        self._scan_tasks: Dict[str, asyncio.Task] = {}

    def _get_symbol_lock(self, symbol: str) -> asyncio.Lock:
        """Return an event-loop-safe per-symbol asyncio.Lock preventing concurrent double-dispatch."""
        base_sym = symbol.rstrip("#").upper()
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        key = (loop_id, base_sym)
        lock = self._symbol_locks.get(key)
        if lock is None:
            # Prune locks from dead/previous loops if registry grows
            if len(self._symbol_locks) > 128:
                self._symbol_locks = {k: v for k, v in self._symbol_locks.items() if k[0] == loop_id}
            lock = asyncio.Lock()
            self._symbol_locks[key] = lock
        return lock

    def _has_idempotency_key(self, db: Session, idempotency_key: Optional[str]) -> bool:
        """Check whether an idempotency key has already been persisted in TradeLedger."""
        if not idempotency_key:
            return False
        existing = (
            db.query(TradeLedger.id)
            .filter(TradeLedger.idempotency_key == idempotency_key)
            .first()
        )
        return existing is not None

    def get_gemini_call_counters(self) -> Dict[str, int]:
        """Lightweight Gemini call/skip counters exposed ONLY on /api/health (zero billing UI)."""
        return dict(self._gemini_counters)

    def check_pre_gemini_gates(
        self,
        symbol: str,
        packet: Any,
        now_dt: datetime,
    ) -> Tuple[bool, str]:
        """
        Run local Gates 1-2 BEFORE any Gemini API call so failing pairs consume zero tokens.
        Gate 1: Session compatibility + news blackout.
        Gate 2: ADR exhaustion (>=85%) + dealing-range extreme (BUY >85% / SELL <15%).
        Returns (passed, reason).
        """
        if packet is None:
            return False, "GATE1_NO_PACKET"

        # Gate 1a: Session compatibility
        try:
            from backend.app.core.instruments import check_session_compatibility
            sess_res = check_session_compatibility(symbol, mode="SCALP", ref_time_utc=now_dt)
            if isinstance(sess_res, dict) and not sess_res.get("allowed", True):
                sess_sw = check_session_compatibility(symbol, mode="SWING", ref_time_utc=now_dt)
                if isinstance(sess_sw, dict) and not sess_sw.get("allowed", True):
                    return False, f"GATE1_SESSION:{sess_res.get('reason', 'OUTSIDE_SESSION')}"
        except Exception:
            pass

        # Gate 1b: High-impact news blackout
        nb = getattr(packet, "news_blackout", None) or {}
        if isinstance(nb, dict) and nb.get("is_blackout"):
            return False, f"GATE1_NEWS_BLACKOUT:{nb.get('event_title', 'Tier-1')}"

        # Gate 2a: ADR exhaustion (>= 85%). `adr_used_pct` is today's high-low range / ADR14 from the target engine:
        # the same number the prompt and the learned rules see.
        adr_used_pct = float((getattr(packet, "short_horizon_targets", None) or {}).get("adr_used_pct") or 0.0)
        if adr_used_pct >= 85.0:
            return False, f"GATE2_ADR_EXHAUSTED:{adr_used_pct:.1f}%>=85%"

        # Gate 2b: Dealing-range extreme vs HTF bias (BUY > 85% or SELL < 15%)
        try:
            sh = getattr(packet, "short_horizon_targets", None) or {}
            dr_pct = sh.get("dealing_range_pct")
            htf_cons = str((getattr(packet, "htf_bias_consensus", None) or {}).get("consensus", "NEUTRAL")).upper()
            if dr_pct is not None:
                dr_val = float(dr_pct)
                if htf_cons == "BULLISH" and dr_val > 85.0:
                    return False, f"GATE2_DEALING_RANGE_EXTREME:BULLISH_AT_{dr_val:.1f}%"
                if htf_cons == "BEARISH" and dr_val < 15.0:
                    return False, f"GATE2_DEALING_RANGE_EXTREME:BEARISH_AT_{dr_val:.1f}%"
        except Exception:
            pass

        return True, "OK"

    def check_price_delta_skip(
        self,
        symbol: str,
        cur_price: float,
        atr: float,
        m15_bar_time: Any,
    ) -> Tuple[bool, str]:
        """Skip Gemini if price moved < 0.3 * ATR AND no new M15 candle closed (reuse last verdict)."""
        sym_u = symbol.rstrip("#").upper()
        prev = self._last_scan_price_state.get(sym_u)
        if not prev or cur_price <= 0 or atr <= 0 or m15_bar_time is None:
            return False, ""
        prev_price, prev_bar = prev
        if str(prev_bar) == str(m15_bar_time) and abs(cur_price - prev_price) < (0.3 * atr):
            return True, (
                f"LOW_DELTA_REUSE: |{cur_price:.5f}-{prev_price:.5f}|={abs(cur_price - prev_price):.5f} "
                f"< 0.3*ATR({0.3 * atr:.5f}) & same M15 bar {m15_bar_time}"
            )
        return False, ""

    def evaluate_kill_switches(
        self,
        db: Session,
        mt5_connected: Optional[bool] = None,
        now_dt: Optional[datetime] = None,
        daily_dd_pct_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Delegate all kill-switch checks to the single-authority RiskGovernor."""
        risk_governor._mt5_disconnect_since_utc = self._mt5_disconnect_since_utc
        res = risk_governor.evaluate_kill_switches(
            db,
            mt5_connected=mt5_connected,
            now_dt=now_dt,
            daily_dd_pct_override=daily_dd_pct_override,
        )
        self._mt5_disconnect_since_utc = risk_governor._mt5_disconnect_since_utc
        if not res.get("tripped"):
            return res

        tripped_type = res.get("type", "KILL_SWITCH")
        tripped_reason = res.get("reason", "")
        try:
            from backend.app.ai_brain.telegram_notifier import telegram_notifier
            loop = asyncio.get_running_loop()
            loop.create_task(
                telegram_notifier.notify_system_guardrail(
                    alert_type=tripped_type,
                    title=f"AUTO-HALT Kill Switch: {tripped_type}",
                    details=tripped_reason,
                    action_taken="Execution mode automatically transitioned to HALTED",
                    severity="CRITICAL",
                )
            )
        except Exception as te:
            logger.debug(f"Kill-switch Telegram alert note: {te}")

        return {"tripped": True, "type": tripped_type, "reason": tripped_reason, "execution_mode": "HALTED"}

    def check_gemini_skip_policy(
        self,
        symbol: str,
        m15_bar_time: Optional[Any],
        htf_consensus: str,
        dealing_range_pct: Optional[float] = None,
        mode: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Phase 6.4 Gemini Cost/Latency Control (no billing UI):
        1. Skip duplicate Stage A Gemini call for the same (symbol, closed M15 bar_time).
        2. Skip Gemini call when HTF consensus is NEUTRAL unless price is at a range-fade extreme
           (dealing_range_pct <= 15% or >= 85%).
        Returns (should_skip: bool, reason: Optional[str]).
        """
        sym_key = symbol.rstrip("#").upper()
        if m15_bar_time is not None:
            cache_key = (sym_key, str(m15_bar_time))
            if cache_key in self._stage_a_plan_cache:
                self._gemini_counters["skipped_cache"] += 1
                return True, f"Stage A cache hit for {sym_key} @ {m15_bar_time}"

        if str(htf_consensus or "NEUTRAL").upper() == "NEUTRAL":
            is_range_fade = (
                dealing_range_pct is not None
                and (float(dealing_range_pct) <= 15.0 or float(dealing_range_pct) >= 85.0)
            )
            if not is_range_fade:
                self._gemini_counters["skipped_neutral_htf"] += 1
                return True, f"HTF consensus NEUTRAL on {sym_key} (not a range-fade extreme); Gemini call skipped"

        return False, None

    @staticmethod
    def select_scan_mode(
        modes: List[str],
        htf_cons: Optional[Dict[str, Any]],
        targets_by_mode: Dict[str, Dict[str, Any]],
        candidate_signals: Optional[Dict[str, Any]] = None,
        bar_time: Any = None,
    ) -> str:
        """
        Pick the horizon this scan evaluates. A mode is tradeable when its trend filter is directional and its
        structure targets pass R:R/spread. When both are, a fired sandbox strategy decides, otherwise SWING and SCALP
        alternate per M15 bar, so neither horizon starves the other (previously SWING won every scan).
        """
        from backend.app.ai_brain.swing_structure_engine import consensus_for_mode

        directional = [m for m in modes if consensus_for_mode(htf_cons, m) in ("BULLISH", "BEARISH")]
        tradeable = [m for m in directional if (targets_by_mode.get(m) or {}).get("valid_target")]
        pool = tradeable or directional or list(modes)
        if len(pool) == 1:
            return pool[0]
        sigs = candidate_signals or {}
        fired = [m for m in pool if sigs.get(f"{m.lower()}_signal")]
        if len(fired) == 1:
            return fired[0]
        try:
            bar_no = int(pd.Timestamp(bar_time).timestamp() // 900)
        except Exception:
            bar_no = 0
        return pool[bar_no % len(pool)]

    def _get_db(self) -> Session:
        return self.session_factory()

    def _sync_pair_schedules(self, db: Session) -> None:
        """Synchronize in-memory scheduler state with TradingPairBot and AppSettings."""
        st = db.query(AppSettings).filter_by(id=1).first()
        global_interval = st.global_scan_interval_sec if st else 300
        now = now_utc()

        pairs = [
            p
            for p in db.query(TradingPairBot).filter_by(enabled=True).all()
            if (p.scalp_enabled or p.swing_enabled)
        ]
        active_symbols = set()

        for p in pairs:
            sym = p.symbol
            active_symbols.add(sym)
            interval = p.scan_interval_sec if p.scan_interval_sec and p.scan_interval_sec > 0 else global_interval

            if sym not in self.pair_schedules:
                self.pair_schedules[sym] = {
                    "symbol": sym,
                    "interval_sec": interval,
                    "next_scan_utc": now,  # Scan immediately on initial boot
                    "last_scan_ist": "Never",
                    "status": "WAITING",
                    "last_decision": "NONE",
                }
            else:
                self.pair_schedules[sym]["interval_sec"] = interval

        # Remove deleted/disabled pairs
        for sym in list(self.pair_schedules.keys()):
            if sym not in active_symbols:
                del self.pair_schedules[sym]

    async def start(self) -> None:
        """Start async scanning, countdown broadcast, trade protection, and reconciliation background loops."""
        if not self._running:
            self._running = True
            with self._get_db() as db:
                self._sync_pair_schedules(db)

            self._loop_task = asyncio.create_task(self._scheduler_loop())
            self._broadcast_task = asyncio.create_task(self._countdown_broadcast_loop())
            # Note: position_manager (10s) and deal_reconciler (10s) run their own dedicated loops
            # started in server.py lifespan, preventing duplicate concurrent SL/partial/reconcile races.
            logger.info("Live Interval Scheduler and countdown broadcast loops started.")

    async def stop(self) -> None:
        """Stop background scheduler loops."""
        self._running = False
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()
        if self._broadcast_task and not self._broadcast_task.done():
            self._broadcast_task.cancel()
        logger.info("Live Interval Scheduler stopped.")

    async def _countdown_broadcast_loop(self) -> None:
        """Broadcast live per-pair countdown telemetry every second on /ws/live."""
        while self._running:
            try:
                now = now_utc()
                countdowns = []

                for sym, sched in list(self.pair_schedules.items()):
                    next_scan = sched.get("next_scan_utc", now)
                    secs_rem = max(0, int((next_scan - now).total_seconds()))
                    countdowns.append({
                        "symbol": sym,
                        "seconds_remaining": secs_rem,
                        "interval_sec": sched.get("interval_sec", 60),
                        "last_scan_ist": sched.get("last_scan_ist", "Never"),
                        "status": sched.get("status", "WAITING"),
                        "last_decision": sched.get("last_decision", "NONE"),
                    })

                await manager.broadcast({
                    "type": "INTERVAL_COUNTDOWNS",
                    "timestamp_ist": to_ist_str(now),
                    "countdowns": countdowns,
                })
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Error in countdown broadcast loop: {e}")

            await asyncio.sleep(1.0)

    async def _scheduler_loop(self) -> None:
        """Continuously inspect per-pair scan timers and trigger analysis."""
        while self._running:
            try:
                now = now_utc()
                with self._get_db() as db:
                    self._sync_pair_schedules(db)
                    st = db.query(AppSettings).filter_by(id=1).first()
                    exec_mode = st.execution_mode if st else "MONITOR"
                    active_acc = st.active_account_type if st else "DEMO"

                    # Always monitor resting pending limits (even if mode changed to COPILOT/MONITOR/HALTED)
                    await self._monitor_pending_limit_orders(db, active_acc)
                    if exec_mode == "COPILOT":
                        self.expire_stale_copilot_setups(db)
                    if exec_mode != "HALTED":
                        ks_res = self.evaluate_kill_switches(db)
                        if ks_res.get("tripped"):
                            exec_mode = "HALTED"

                    # Automated Daily Cache Hygiene Check
                    if getattr(st, "cache_auto_daily_enabled", True):
                        purge_hr = getattr(st, "cache_daily_purge_hour_utc", 0)
                        purge_min = getattr(st, "cache_daily_purge_minute_utc", 5)
                        last_cl = getattr(st, "cache_last_cleared_at_utc", None)
                        if last_cl is not None and last_cl.tzinfo is None:
                            last_cl = last_cl.replace(tzinfo=timezone.utc)
                        should_purge = False
                        if now.hour == purge_hr and now.minute >= purge_min:
                            if last_cl is None or (now - last_cl).total_seconds() > 72000:
                                should_purge = True
                        if should_purge:
                            cache_manager.purge_stale_entries(reason="SCHEDULED_DAILY_PURGE", db=db)

                if exec_mode == "HALTED":
                    for sched in self.pair_schedules.values():
                        sched["status"] = "HALTED"
                    await asyncio.sleep(2.0)
                    continue

                for sym, sched in list(self.pair_schedules.items()):
                    if now >= sched.get("next_scan_utc", now):
                        interval = sched.get("interval_sec", 60)
                        sched["next_scan_utc"] = now + timedelta(seconds=interval)
                        prev_task = self._scan_tasks.get(sym)
                        if prev_task is not None and not prev_task.done():
                            # [FIX] Previous scan (e.g. slow Gemini call) still running: never overlap scans per symbol.
                            logger.debug(f"Skipping scan for {sym}: previous scan still in progress.")
                            continue
                        sched["status"] = "ANALYZING"
                        self._scan_tasks[sym] = asyncio.create_task(self._run_scan_task(sym))
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in scheduler loop: {e}")

            await asyncio.sleep(1.0)

    async def _run_scan_task(self, sym: str) -> None:
        """[FIX] Wrapper so a failing background scan is logged and the pair status never sticks at ANALYZING."""
        try:
            await self.execute_pair_scan(sym)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Background scan failed for {sym}: {type(e).__name__}: {e}")
            if sym in self.pair_schedules:
                self.pair_schedules[sym]["status"] = "ERROR"
                self.pair_schedules[sym]["last_decision"] = "SCAN_ERROR"
        finally:
            sched = self.pair_schedules.get(sym)
            if sched is not None and sched.get("status") == "ANALYZING":
                sched["status"] = "IDLE"

    async def _monitor_pending_limit_orders(self, db: Session, active_account: str) -> None:
        """Monitor resting pending limit orders: detect broker fills, cancel if structure invalidated, or expire."""
        try:
            pending_trades = (
                db.query(TradeLedger)
                .filter_by(account_type=active_account.upper(), status="PENDING")
                .all()
            )
            if not pending_trades:
                return

            if not mt5_connector.is_connected:
                return

            for trade in pending_trades:
                try:
                    order_ticket = trade.order_ticket or trade.position_id
                    sym = trade.symbol
                    clean_sym = sym.rstrip("#")
                    candidates = [sym, clean_sym, f"{clean_sym}#"]
                    sl_val = float(trade.sl)
                    direction = trade.direction

                    def _inspect_and_maybe_cancel(
                        _cands=candidates,
                        _ticket=order_ticket,
                        _dir=direction,
                        _sl=sl_val,
                    ):
                        import MetaTrader5 as mt5

                        actual_sym = None
                        tick = None
                        for s in _cands:
                            inf = mt5.symbol_info(s)
                            if inf is not None:
                                actual_sym = s
                                tick = mt5.symbol_info_tick(s)
                                break
                        if not actual_sym or not tick:
                            return {"state": "NO_QUOTE"}

                        mt5_orders = mt5.orders_get(ticket=_ticket)
                        if mt5_orders and len(mt5_orders) > 0:
                            invalidated = (
                                (_dir == "BUY" and _sl > 0 and tick.bid <= _sl)
                                or (_dir == "SELL" and _sl > 0 and tick.ask >= _sl)
                            )
                            if invalidated:
                                mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE, "order": _ticket})
                                return {"state": "INVALIDATED"}
                            return {"state": "STILL_PENDING"}

                        positions = mt5.positions_get(ticket=_ticket)
                        if positions and len(positions) > 0:
                            pos = positions[0]
                            return {
                                "state": "FILLED_OPEN",
                                "ticket": int(pos.ticket),
                                "price_open": float(pos.price_open),
                            }

                        try:
                            hist = mt5.history_deals_get(position=_ticket)
                        except Exception:
                            hist = None
                        entry_deals = [
                            d for d in (hist or [])
                            if getattr(d, "entry", None) == getattr(mt5, "DEAL_ENTRY_IN", 0)
                        ]
                        if entry_deals:
                            return {
                                "state": "FILLED_HISTORY",
                                "position_id": int(getattr(entry_deals[0], "position_id", 0) or _ticket),
                                "price": float(entry_deals[0].price),
                            }
                        return {"state": "EXPIRED"}

                    outcome = await mt5_actor.run_position(_inspect_and_maybe_cancel)
                    st_tag = outcome.get("state")

                    if st_tag in ("NO_QUOTE", "STILL_PENDING"):
                        continue
                    if st_tag == "INVALIDATED":
                        logger.info(
                            f"Invalidating resting {direction} limit #{order_ticket} on {sym}: "
                            f"price breached SL {sl_val} before fill."
                        )
                        trade.status = "CANCELLED"
                        trade.exit_reason = "STRUCTURE_INVALIDATED_BEFORE_FILL"
                        db.commit()
                        try:
                            from backend.app.ai_brain.telegram_notifier import telegram_notifier
                            asyncio.create_task(
                                telegram_notifier.notify_limit_filled_or_expired(
                                    ticket=order_ticket,
                                    symbol=sym,
                                    direction=direction,
                                    action="CANCELLED",
                                    reason="Structure invalidated before fill (price reached SL)",
                                )
                            )
                        except Exception as te:
                            logger.debug(f"Limit cancelled Telegram alert note: {te}")
                        continue
                    if st_tag == "FILLED_OPEN":
                        pos_ticket = outcome["ticket"]
                        pos_price = outcome["price_open"]
                        trade.status = "OPEN"
                        trade.position_id = pos_ticket
                        trade.entry_price = Decimal(str(pos_price))
                        trade.opened_at_utc = now_utc()
                        db.commit()
                        logger.info(f"Resting limit #{order_ticket} filled on broker at {pos_price}! Position OPEN.")
                        await manager.broadcast({
                            "type": "POSITION_OPENED",
                            "trade_id": trade.id,
                            "symbol": sym,
                            "ticket": pos_ticket,
                            "direction": trade.direction,
                            "lots": float(trade.lots),
                            "entry_price": float(pos_price),
                            "sl": float(trade.sl),
                            "tp2": float(trade.tp2),
                        })
                        try:
                            from backend.app.ai_brain.telegram_notifier import telegram_notifier
                            asyncio.create_task(
                                telegram_notifier.notify_limit_filled_or_expired(
                                    ticket=pos_ticket,
                                    symbol=sym,
                                    direction=trade.direction,
                                    action="FILLED",
                                    fill_price=float(pos_price),
                                    lots=float(trade.lots),
                                    sl=float(trade.sl),
                                    tp1=float(trade.tp1 or 0.0),
                                    tp2=float(trade.tp2 or 0.0),
                                )
                            )
                        except Exception as te:
                            logger.debug(f"Limit filled Telegram alert note: {te}")
                        continue
                    if st_tag == "FILLED_HISTORY":
                        trade.status = "OPEN"
                        trade.position_id = int(outcome["position_id"])
                        trade.entry_price = Decimal(str(float(outcome["price"])))
                        db.commit()
                        logger.info(f"Resting limit #{order_ticket} on {sym} filled and is no longer resting; handed to reconciler.")
                        continue

                    trade.status = "CANCELLED"
                    trade.exit_reason = "EXPIRED_OR_CANCELLED"
                    db.commit()
                    try:
                        from backend.app.ai_brain.telegram_notifier import telegram_notifier
                        asyncio.create_task(
                            telegram_notifier.notify_limit_filled_or_expired(
                                ticket=order_ticket,
                                symbol=sym,
                                direction=trade.direction,
                                action="EXPIRED",
                                reason="Expired or cancelled on MT5 terminal",
                            )
                        )
                    except Exception as te:
                        logger.debug(f"Limit expired Telegram alert note: {te}")
                except Exception as ex:
                    logger.debug(f"Error monitoring pending order #{trade.id}: {ex}")
        except Exception as e:
            logger.debug(f"Pending limit monitor exception: {e}")

    def _check_symbol_open_position_lock(self, symbol: str, db: Session) -> Tuple[bool, str]:
        """
        Strict 1-Position-Per-Symbol Lock (Zero Stacking, Zero Self-Hedging):
        Normalizes base_sym = symbol.rstrip('#').upper().
        Checks live MT5 positions & orders PLUS MySQL TradeLedger records.
        If >= 1 open position or pending order exists in ANY mode (SCALP, SWING, MANUAL)
        or ANY direction (BUY, SELL), blocks new entries immediately.
        """
        base_sym = symbol.rstrip("#").upper()

        # 1. Check live MT5 broker positions & pending orders strictly via mt5_actor
        if mt5_connector.is_connected:
            try:
                def _fetch_pos_and_orders():
                    import MetaTrader5 as mt5
                    return list(mt5.positions_get() or []), list(mt5.orders_get() or [])

                live_positions, live_orders = mt5_actor.execute_sync(_fetch_pos_and_orders)
                for p in live_positions:
                    if p.symbol.rstrip("#").upper() == base_sym:
                        return (
                            False,
                            f"SKIP_POSITION_ALREADY_OPEN: Live MT5 position #{p.ticket} already active on {base_sym} ({p.type} {p.volume} lots)",
                        )
                for o in live_orders:
                    if o.symbol.rstrip("#").upper() == base_sym:
                        return (
                            False,
                            f"SKIP_POSITION_ALREADY_OPEN: Resting MT5 order #{o.ticket} already exists on {base_sym}",
                        )
            except Exception as e:
                logger.debug(f"MT5 position check error: {e}")

        # 2. Check MySQL TradeLedger strictly for the active account (excludes PAPER & other account, includes SUBMITTING)
        st_lock = db.query(AppSettings).filter_by(id=1).first()
        active_acc = (st_lock.active_account_type if st_lock and st_lock.active_account_type else "DEMO").upper()
        active_db_trades = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.status.in_(["OPEN", "PARTIAL_TP1", "PENDING", "SUBMITTING"]),
                TradeLedger.account_type == active_acc,
            )
            .all()
        )
        for t in active_db_trades:
            if t.symbol.rstrip("#").upper() == base_sym:
                return (
                    False,
                    f"SKIP_POSITION_ALREADY_OPEN: Trade #{t.id} ({t.status} {t.direction} {t.mode}) already recorded on {base_sym}",
                )

        return True, "OK"

    def _check_candle_close_gate(
        self,
        symbol: str,
        mode: str,
        execution_tf: str,
        candle_time: Optional[Any] = None,
    ) -> Tuple[bool, str]:
        """
        Candle-Close Execution Gate:
        Ensures a symbol is evaluated only once per newly closed candle on its assigned execution_tf,
        preventing intra-minute spam / tick chasing.
        """
        base_sym = symbol.rstrip("#").upper()
        key = (base_sym, mode.upper(), execution_tf.upper())

        if candle_time is None:
            return True, "OK"

        last_time = self._last_scanned_candle_time.get(key)
        if last_time is not None and candle_time <= last_time:
            return (
                False,
                f"SKIP_CANDLE_ALREADY_SCANNED: Candle {candle_time} already scanned on {base_sym} {execution_tf}",
            )

        return True, "OK"

    def _check_post_exit_cooldown(self, symbol: str, mode: str, db: Session) -> Tuple[bool, str]:
        """
        Mandatory Post-Exit Cooldown Timer:
        If last closed trade exit_reason was SL_HIT, MANUAL_MOBILE, MANUAL_TERMINAL, STOP_OUT, or MARGIN_STOP_OUT:
        - 30 minutes for SCALP
        - 240 minutes (4 hours) for SWING
        """
        base_sym = symbol.rstrip("#").upper()
        cooldown_sec = 1800 if mode.upper() == "SCALP" else 14400

        recent_trades = (
            db.query(TradeLedger)
            .filter(TradeLedger.status == "CLOSED", TradeLedger.account_type != "PAPER")
            .order_by(TradeLedger.closed_at_utc.desc())
            .limit(50)
            .all()
        )

        last_for_sym = None
        for t in recent_trades:
            if t.symbol.rstrip("#").upper() == base_sym:
                last_for_sym = t
                break

        if last_for_sym and last_for_sym.closed_at_utc:
            reason = last_for_sym.exit_reason or ""
            if reason in ("SL_HIT", "MANUAL_MOBILE", "MANUAL_TERMINAL", "STOP_OUT", "MARGIN_STOP_OUT"):
                closed_at = last_for_sym.closed_at_utc
                if closed_at.tzinfo is None:
                    closed_at = closed_at.replace(tzinfo=timezone.utc)
                now = now_utc()
                elapsed = (now - closed_at).total_seconds()
                if elapsed < cooldown_sec:
                    rem_sec = int(cooldown_sec - elapsed)
                    return (
                        False,
                        f"COOLDOWN_ACTIVE: {base_sym} in cooldown after {reason} ({rem_sec}s remaining for {mode})",
                    )

        return True, "OK"

    def _check_portfolio_and_correlation_caps(
        self,
        symbol: str,
        direction: str,
        proposed_risk_pct: float,
        db: Session,
    ) -> Tuple[bool, str]:
        """
        Enforce Portfolio Ceilings & Cross-Asset Correlation Buckets:
        1. Max 5 concurrent global open positions.
        2. Max 2.50% total open portfolio risk.
        3. Energy Crude: Max 1 open position total across OILCash# and BRENTCash#.
        4. Precious Metals: Max 1 open position in the same direction across GOLD# and SILVER#.
        5. Crypto: Max 2 open positions total across BTCUSD#, ETHUSD#, SOLUSD#, XRPUSD#.
        6. FX Currency Exposure: Max 2 directionally identical exposures to any single currency.
        """
        base_sym = symbol.rstrip("#").upper()

        # Query all open trades in DB (exclude PAPER rows from live/demo risk caps)
        open_trades = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.status.in_(["OPEN", "PARTIAL_TP1", "PENDING"]),
                TradeLedger.account_type != "PAPER",
            )
            .all()
        )

        # Global position ceiling
        if len(open_trades) >= 5:
            return False, f"PORTFOLIO_CAP_REACHED: Global limit of 5 concurrent open positions reached ({len(open_trades)} active)"

        # 1. Crude Energy Group
        if base_sym in CRUDE_SYMBOLS:
            for t in open_trades:
                if t.symbol.rstrip("#").upper() in CRUDE_SYMBOLS:
                    return (
                        False,
                        f"CORRELATION_LIMIT_ENERGY: Max 1 open position across OILCash# and BRENTCash# (Trade #{t.id} {t.symbol} is active)",
                    )

        # 2. Precious Metals Group
        if base_sym in METALS_SYMBOLS:
            for t in open_trades:
                if t.symbol.rstrip("#").upper() in METALS_SYMBOLS and t.direction.upper() == direction.upper():
                    return (
                        False,
                        f"CORRELATION_LIMIT_METALS: Max 1 open position in same direction ({direction}) for Metals (Trade #{t.id} {t.symbol} {t.direction} is active)",
                    )

        # 3. Crypto Group
        if base_sym in CRYPTO_SYMBOLS:
            crypto_count = sum(1 for t in open_trades if t.symbol.rstrip("#").upper() in CRYPTO_SYMBOLS)
            if crypto_count >= 2:
                return (
                    False,
                    f"CORRELATION_LIMIT_CRYPTO: Max 2 concurrent open positions for Crypto ({crypto_count} active)",
                )

        # Global risk ceiling (evaluated after the specific bucket caps so the rejection reason is the most specific one)
        # [FIX] Previously every open trade counted as a flat 0.50% even though SWING trades risk 1.00%
        # by default, so the 2.50% portfolio ceiling under-counted real open risk (up to 2x).
        st_risk = db.query(AppSettings).filter_by(id=1).first()
        from backend.app.core.risk_governor import RiskGovernorConfig, style_risk_ceiling
        _rg_cfg = RiskGovernorConfig.from_settings(st_risk)
        _max_open_risk_pct = float(_rg_cfg.max_total_open_risk_pct)
        _active_acc = st_risk.active_account_type if st_risk else "DEMO"
        _scalp_r = style_risk_ceiling("SCALP", st_risk)
        _swing_r = style_risk_ceiling("SWING", st_risk)
        _acc_snap_cap = account_state_service.get_account_state(db=db, account_type=_active_acc, now_dt=now_utc())
        if _acc_snap_cap.equity > 0:
            from backend.app.ai_brain.portfolio_risk import compute_open_portfolio_risk
            _cur_risk_info = compute_open_portfolio_risk(open_trades, proposed_risk_usd=0.0, proposed_risk_r=0.0)
            total_open_risk = (float(_cur_risk_info.get("open_risk_usd", 0.0) or 0.0) / _acc_snap_cap.equity) * 100.0
        else:
            total_open_risk = sum(
                _swing_r if (t.mode or "").upper() == "SWING" else _scalp_r for t in open_trades
            )
        if total_open_risk + proposed_risk_pct > _max_open_risk_pct + 1e-4:
            return (
                False,
                f"PORTFOLIO_RISK_CAP_BREACHED: Open risk ({total_open_risk:.2f}%) + proposed ({proposed_risk_pct:.2f}%) exceeds {_max_open_risk_pct:.2f}% RiskGovernor ceiling",
            )

        # 4. FX Currency Exposure & Phase 2.4 Portfolio Overlap (Net Currency + Open Risk R/USD)
        st_cfg = db.query(AppSettings).filter_by(id=1).first()
        max_net_ccy = int(getattr(st_cfg, "max_net_currency_exposure", 2) or 2) if st_cfg else 2
        max_open_risk_usd = float(getattr(st_cfg, "max_total_open_risk_usd", 250.0) or 250.0) if st_cfg else 250.0
        max_open_risk_r = float(getattr(st_cfg, "max_total_open_risk_r", 5.0) or 5.0) if st_cfg else 5.0

        proposed_fx = decompose_fx_symbol(symbol, direction)
        if proposed_fx:
            _, _, p_long, p_short = proposed_fx
            long_counts: Dict[str, int] = {c: 0 for c in FX_CURRENCIES}
            short_counts: Dict[str, int] = {c: 0 for c in FX_CURRENCIES}

            for t in open_trades:
                decomp = decompose_fx_symbol(t.symbol, t.direction)
                if decomp:
                    _, _, t_long, t_short = decomp
                    if t_long in long_counts:
                        long_counts[t_long] += 1
                    if t_short in short_counts:
                        short_counts[t_short] += 1

            if long_counts.get(p_long, 0) >= max_net_ccy:
                return (
                    False,
                    f"FX_CORRELATION_LIMIT / NET_CURRENCY_EXPOSURE_CAP: Adding {direction} {symbol} creates >{max_net_ccy} Long exposures for {p_long} ({long_counts[p_long]} active)",
                )
            if short_counts.get(p_short, 0) >= max_net_ccy:
                return (
                    False,
                    f"FX_CORRELATION_LIMIT / NET_CURRENCY_EXPOSURE_CAP: Adding {direction} {symbol} creates >{max_net_ccy} Short exposures for {p_short} ({short_counts[p_short]} active)",
                )

            # 5. Same-Currency Opposing-Direction Self-Hedging Lock (e.g. GBPUSD# BUY + GBPJPY# SELL)
            planned_trades = (
                db.query(TradeLedger)
                .filter(TradeLedger.status == "PLANNED", TradeLedger.account_type != "PAPER")
                .all()
            )
            for pt in planned_trades:
                decomp = decompose_fx_symbol(pt.symbol, pt.direction)
                if decomp:
                    _, _, t_long, t_short = decomp
                    if t_long in long_counts:
                        long_counts[t_long] += 1
                    if t_short in short_counts:
                        short_counts[t_short] += 1

            if short_counts.get(p_long, 0) > 0:
                return (
                    False,
                    f"BLOCK_CURRENCY_CONFLICT: {direction} {symbol} requires LONG {p_long}, conflicting with active/pending SHORT {p_long} exposure.",
                )
            if long_counts.get(p_short, 0) > 0:
                return (
                    False,
                    f"BLOCK_CURRENCY_CONFLICT: {direction} {symbol} requires SHORT {p_short}, conflicting with active/pending LONG {p_short} exposure.",
                )

        # 6. Phase 2.4 Unified Portfolio Overlap Check (net currency exposure + total open risk R/USD)
        # [FIX] Include the proposed trade's own USD risk (was hard-coded 0.0, so the USD cap ignored it).
        proposed_usd = 0.0
        try:
            _snap = account_state_service.get_account_state(db=db)
            if _snap.equity > 0:
                _max_dollar = float(getattr(st_cfg, "max_dollar_risk_per_trade", 50.0) or 50.0) if st_cfg else 50.0
                proposed_usd = min(_snap.equity * float(proposed_risk_pct) / 100.0, _max_dollar)
        except Exception:
            proposed_usd = 0.0
        overlap_ok, overlap_msg, _ = check_portfolio_overlap(
            symbol=symbol,
            direction=direction,
            open_trades=open_trades,
            max_net_currency_exposure=max_net_ccy,
            max_total_open_risk_usd=max_open_risk_usd,
            max_total_open_risk_r=max_open_risk_r,
            proposed_risk_usd=proposed_usd,
            proposed_risk_r=1.0,
        )
        if not overlap_ok:
            return False, overlap_msg

        return True, "OK"

    def _record_circuit_breaker_event(
        self,
        db: Session,
        *,
        title: str,
        severity: str,
        details: Dict[str, Any],
        account_type: Optional[str] = None,
    ) -> None:
        """Persist a circuit-breaker trip/reset to system_health_events so its reason survives restarts."""
        try:
            db.add(
                SystemHealthEvent(
                    event_time_utc=now_utc(),
                    account_type=account_type,
                    component="CIRCUIT_BREAKER",
                    severity=severity,
                    title=title[:250],
                    details_json=json.dumps(details, default=str),
                )
            )
            db.commit()
        except Exception as exc:
            logger.warning(f"Circuit breaker event persist failed: {exc}")
            try:
                db.rollback()
            except Exception:
                pass

    def get_last_circuit_breaker_event(self, db: Session) -> Optional[Dict[str, Any]]:
        """Latest persisted circuit-breaker / kill-switch event for the header (even after the trip cleared)."""
        try:
            row = (
                db.query(SystemHealthEvent)
                .filter(SystemHealthEvent.component.in_(["CIRCUIT_BREAKER", "KILL_SWITCH"]))
                .order_by(SystemHealthEvent.id.desc())
                .first()
            )
        except Exception:
            return None
        if row is None:
            return None
        try:
            details = json.loads(row.details_json or "{}")
        except Exception:
            details = {}
        return {
            "component": row.component,
            "severity": row.severity,
            "title": row.title,
            "reason": details.get("reason") or details.get("note"),
            "at_utc": row.event_time_utc.isoformat() if row.event_time_utc else None,
            "at_ist": to_ist_str(row.event_time_utc) if row.event_time_utc else None,
        }

    def _check_daily_drawdown_circuit_breaker(self, db: Session) -> Tuple[bool, str]:
        """Delegate drawdown and consecutive-loss checks to the single-authority RiskGovernor."""
        from backend.app.core.account_state import AccountSnapshot

        now = now_utc()

        # Check existing active trip (preserved for in-memory reset/unit tests)
        if self.circuit_breaker_tripped:
            if self.circuit_breaker_until_utc and now < self.circuit_breaker_until_utc:
                return (
                    False,
                    f"CIRCUIT_BREAKER_ACTIVE: Tripped until {to_ist_str(self.circuit_breaker_until_utc)}: {self.circuit_breaker_reason}",
                )
            self.circuit_breaker_tripped = False
            self.circuit_breaker_reason = None
            self.circuit_breaker_until_utc = None

        raw_snap = account_state_service.get_account_state(db=db, now_dt=now)
        st_cb = db.query(AppSettings).filter_by(id=1).first()
        active_acc = (st_cb.active_account_type if st_cb and st_cb.active_account_type else "DEMO").upper()

        # Normalize snapshot (handles lightweight SimpleNamespace mocks in unit tests)
        eq = float(getattr(raw_snap, "equity", 0.0) or 0.0)
        flt = float(getattr(raw_snap, "floating_pnl", 0.0) or 0.0)
        snap = AccountSnapshot(
            account_type=active_acc,
            equity=eq,
            balance=float(getattr(raw_snap, "balance", eq) or eq),
            margin=float(getattr(raw_snap, "margin", 0.0) or 0.0),
            free_margin=float(getattr(raw_snap, "free_margin", eq) or eq),
            floating_pnl=flt,
            source=str(getattr(raw_snap, "source", "DB_PROFILE") or "DB_PROFILE"),
            as_of_utc=getattr(raw_snap, "as_of_utc", now),
            age_seconds=getattr(raw_snap, "age_seconds", 0.0),
            is_stale=bool(getattr(raw_snap, "is_stale", False)),
            login=getattr(raw_snap, "login", None),
        )

        # Evaluate drawdown/consecutive-loss rules via RiskGovernor (single source of truth)
        dec = risk_governor.evaluate_pre_trade(
            db,
            symbol="GOLD#",
            direction="BUY",
            mode="SCALP",
            proposed_risk_pct=0.0,
            proposed_risk_usd=0.0,
            account_type=active_acc,
            account_snapshot_override=snap,
            now_dt=now,
            commit_state=False,
        )
        today_consec_sl = int((dec.metrics or {}).get("today_consecutive_sl_hits", 0))
        tripped_reason = None
        if not dec.allowed and dec.code in (
            "DAILY_DD_LIMIT",
            "DAILY_DD_HALTED",
            "WEEKLY_DD_LIMIT",
            "WEEKLY_DD_LOCKED",
            "WEEKLY_DD_ACK_REQUIRED",
            "MONTHLY_DD_LIMIT",
            "MONTHLY_DD_REVIEW_REQUIRED",
            "CONSECUTIVE_LOSS_PAUSE",
            "CONSECUTIVE_LOSS_PAUSED",
        ):
            tripped_reason = (
                f"4 consecutive SL_HIT trades today ({dec.reason})"
                if dec.code in ("CONSECUTIVE_LOSS_PAUSE", "CONSECUTIVE_LOSS_PAUSED")
                else dec.reason
            )
        elif today_consec_sl >= 4:
            tripped_reason = f"4 consecutive SL_HIT trades today ({today_consec_sl} in a row)"

        # Fresh drawdown measurements must not latch the breaker on a glitched equity reading.
        # Realized ledger losses are hard evidence and latch immediately; equity-only breaches need a
        # reliable MT5_LIVE reading confirmed on two consecutive checks.
        fresh_dd_codes = {"DAILY_DD_LIMIT", "WEEKLY_DD_LIMIT", "MONTHLY_DD_LIMIT"}
        cb_key = f"{active_acc}:CB"
        if tripped_reason is not None and dec.code in fresh_dd_codes:
            m = dec.metrics or {}
            try:
                from backend.app.core.risk_governor import RiskGovernorConfig

                cfg_cb = RiskGovernorConfig.from_settings(st_cb)
                d_base = float(m.get("daily_baseline_equity") or 0.0)
                w_base = float(m.get("weekly_baseline_equity") or 0.0)
                ledger_daily = (-float(m.get("realized_today_usd") or 0.0) / d_base * 100.0) if d_base > 0 else 0.0
                ledger_weekly = (-float(m.get("realized_week_usd") or 0.0) / w_base * 100.0) if w_base > 0 else 0.0
                ledger_confirmed = (
                    (dec.code == "DAILY_DD_LIMIT" and ledger_daily >= cfg_cb.daily_dd_limit_pct)
                    or (dec.code == "WEEKLY_DD_LIMIT" and ledger_weekly >= cfg_cb.weekly_dd_limit_pct)
                )
            except Exception:
                ledger_confirmed = False
            if not ledger_confirmed:
                eq_ok, eq_reason = risk_governor.assess_equity_reliability(db, snap)
                if not eq_ok:
                    risk_governor.confirm_breach(cb_key, False)
                    logger.warning(
                        f"Circuit breaker NOT latched: {dec.code} came from an unreliable equity reading "
                        f"({eq_reason}, source={snap.source}, equity={snap.equity}). Entry skipped for this check only."
                    )
                    return False, f"CIRCUIT_BREAKER_HOLD: equity reading unreliable ({eq_reason}); {dec.reason}"
                if not risk_governor.confirm_breach(cb_key, True):
                    logger.warning(f"Circuit breaker breach observed once ({dec.reason}); awaiting confirmation before latching.")
                    return False, f"CIRCUIT_BREAKER_HOLD: drawdown breach awaiting confirmation; {dec.reason}"
        elif tripped_reason is None:
            risk_governor.confirm_breach(cb_key, False)

        if tripped_reason is not None:
            risk_governor.confirm_breach(cb_key, False)
            self.circuit_breaker_tripped = True
            self.circuit_breaker_until_utc = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1, minutes=5)
            self.circuit_breaker_reason = tripped_reason
            self.circuit_breaker_tripped_at_utc = now
            self.circuit_breaker_code = dec.code
            logger.critical(f"RiskGovernor Circuit Breaker Tripped! {tripped_reason}")
            self._record_circuit_breaker_event(
                db,
                title=f"Circuit Breaker Tripped ({dec.code})",
                severity="CRITICAL",
                details={
                    "code": dec.code,
                    "reason": tripped_reason,
                    "until_utc": self.circuit_breaker_until_utc.isoformat(),
                    "equity_snapshot": {
                        "equity": snap.equity,
                        "source": snap.source,
                        "is_stale": snap.is_stale,
                        "login": snap.login,
                    },
                    "metrics": {
                        k: (dec.metrics or {}).get(k)
                        for k in (
                            "daily_baseline_equity", "weekly_baseline_equity", "peak_equity", "realized_today_usd",
                            "floating_pnl_usd", "daily_dd_pct", "weekly_dd_pct", "peak_dd_pct",
                            "consecutive_losses", "today_consecutive_sl_hits",
                        )
                    },
                },
                account_type=active_acc,
            )
            try:
                from backend.app.ai_brain.telegram_notifier import telegram_notifier
                loop = asyncio.get_running_loop()
                loop.create_task(
                    telegram_notifier.notify_system_guardrail(
                        alert_type="CIRCUIT_BREAKER",
                        title=f"RiskGovernor Trip ({dec.code})",
                        details=tripped_reason,
                        action_taken="Autonomous Order Entry Paused",
                        severity="CRITICAL",
                    )
                )
            except Exception as te:
                logger.debug(f"Circuit breaker Telegram alert note: {te}")
            return False, f"CIRCUIT_BREAKER_TRIPPED: {tripped_reason}"

        return True, "OK"

    def get_guardrail_status(self, db: Session) -> Dict[str, Any]:
        """Telemetry snapshot for frontend risk guardrails bar."""
        now = now_utc()
        st = db.query(AppSettings).filter_by(id=1).first()
        active_type = st.active_account_type if st else "DEMO"
        scan_int_min = round(float(st.global_scan_interval_sec or 300) / 60.0, 1) if st else 3.0
        from backend.app.core.risk_governor import style_risk_ceiling
        scalp_risk = style_risk_ceiling("SCALP", st)
        swing_risk = style_risk_ceiling("SWING", st)

        from backend.app.core.risk_governor import RiskGovernorConfig
        from backend.app.ai_brain.portfolio_risk import compute_open_portfolio_risk

        rg_cfg = RiskGovernorConfig.from_settings(st)
        open_trades = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.status.in_(["OPEN", "PARTIAL_TP1", "PENDING"]),
                TradeLedger.account_type == active_type,
            )
            .all()
        )
        open_count = len(open_trades)

        # Check circuit breaker
        is_tripped = bool(self.circuit_breaker_tripped and self.circuit_breaker_until_utc and now < self.circuit_breaker_until_utc)

        # Fetch recent closed trades once to avoid redundant queries across all pairs
        recent_closed = (
            db.query(TradeLedger)
            .filter(TradeLedger.status == "CLOSED", TradeLedger.account_type == active_type)
            .order_by(TradeLedger.closed_at_utc.desc())
            .limit(50)
            .all()
        )
        latest_by_sym: Dict[str, Any] = {}
        for t in recent_closed:
            bs = (t.symbol or "").rstrip("#").upper()
            if bs not in latest_by_sym:
                latest_by_sym[bs] = t

        cooldowns: Dict[str, str] = {}
        for sym in list(self.pair_schedules.keys()):
            bs = sym.rstrip("#").upper()
            lt = latest_by_sym.get(bs)
            if lt and lt.closed_at_utc:
                reason = lt.exit_reason or ""
                if reason in ("SL_HIT", "MANUAL_MOBILE", "MANUAL_TERMINAL", "STOP_OUT", "MARGIN_STOP_OUT"):
                    c_at = lt.closed_at_utc
                    if c_at.tzinfo is None:
                        c_at = c_at.replace(tzinfo=timezone.utc)
                    elapsed = (now - c_at).total_seconds()
                    if elapsed < 1800:
                        rem = int(1800 - elapsed)
                        cooldowns[sym] = f"COOLDOWN_ACTIVE: {bs} in cooldown ({rem}s remaining for SCALP)"

        acc_snap = account_state_service.get_account_state(db=db, account_type=active_type, now_dt=now)
        equity = acc_snap.equity
        floating_pnl = acc_snap.floating_pnl

        # Compute actual live SL dollar open risk % against live equity (matching RiskGovernor),
        # instead of blindly summing configured scalp_risk_pct/swing_risk_pct per open row.
        open_risk_info = compute_open_portfolio_risk(open_trades, proposed_risk_usd=0.0, proposed_risk_r=0.0)
        open_risk_usd = float(open_risk_info.get("open_risk_usd", 0.0) or 0.0)
        total_risk_pct = round((open_risk_usd / equity) * 100.0, 2) if equity > 0 else 0.0
        max_open_risk_pct = round(float(rg_cfg.max_total_open_risk_pct), 2)

        # Live next scan seconds across active pair schedules
        secs_list = [
            max(0, int((s["next_scan_utc"] - now).total_seconds()))
            for s in self.pair_schedules.values()
            if "next_scan_utc" in s
        ]
        next_scan_sec = min(secs_list) if secs_list else int(scan_int_min * 60)

        # Market session derivation from UTC hour (SSOT in core/instruments.py)
        session_name = infer_session_display_name(now)

        return {
            "next_scan_seconds": next_scan_sec,
            "scan_interval_minutes": scan_int_min,
            "open_positions_count": open_count,
            "max_positions": 5,
            "max_positions_limit": 5,
            "open_risk_pct": total_risk_pct,
            "open_risk_usd": round(open_risk_usd, 2),
            "max_risk_pct": max_open_risk_pct,
            "max_risk_limit_pct": max_open_risk_pct,
            "live_small_risk_pct": round(float(rg_cfg.live_small_risk_pct), 2),
            "daily_dd_limit_pct": round(float(rg_cfg.daily_dd_limit_pct), 2),
            "configured_scalp_risk_pct": scalp_risk,
            "configured_swing_risk_pct": swing_risk,
            "circuit_breaker_status": "PAUSED" if is_tripped else "HEALTHY",
            "circuit_breaker": {
                "status": "PAUSED" if is_tripped else "HEALTHY",
                "tripped": is_tripped,
                "reason": self.circuit_breaker_reason if is_tripped else None,
                "until_ist": to_ist_str(self.circuit_breaker_until_utc) if is_tripped and self.circuit_breaker_until_utc else None,
                "code": getattr(self, "circuit_breaker_code", None) if is_tripped else None,
                "last_event": self.get_last_circuit_breaker_event(db),
            },
            "account_equity": equity,
            "floating_pnl": floating_pnl,
            "mt5_connected": bool(mt5_connector.is_connected),
            "is_demo": active_type == "DEMO",
            "active_session": session_name,
            "cooldowns": cooldowns,
        }

    async def execute_pair_scan(
        self,
        symbol: str,
        custom_timeframe_dfs: Optional[Dict[str, Any]] = None,
        account_type: Optional[str] = None,
        db: Optional[Session] = None,
        bypass_circuit_breaker: bool = False,
    ) -> Optional[GeminiAnalysisReport]:
        """
        Execute full supervisory scan for a pair:
        1. Compile MarketPacket
        2. Analyze with GeminiSupervisor
        3. Route through Execution Mode (AUTO, COPILOT, MONITOR, HALTED)
        """
        now = now_utc()
        close_db = False
        if db is None:
            db = self._get_db()
            close_db = True

        try:
            st = db.query(AppSettings).filter_by(id=1).first()
            active_account = account_type or (st.active_account_type if st else "DEMO")
            exec_mode = st.execution_mode if st else "MONITOR"

            pair = db.query(TradingPairBot).filter(
                (TradingPairBot.symbol == symbol) | (TradingPairBot.symbol == f"{symbol}#")
            ).first()

            if not pair:
                logger.warning(f"Scan aborted: Pair '{symbol}' not found in database.")
                return None

            if not pair.enabled or (not pair.scalp_enabled and not pair.swing_enabled):
                logger.info(
                    f"Scan skipped: Pair '{symbol}' disabled "
                    f"(enabled={pair.enabled}, scalp={pair.scalp_enabled}, swing={pair.swing_enabled})."
                )
                return None

            # Both horizons are evaluated; session and cooldown rules differ per mode and only drop the mode they apply to.
            scan_modes = [m for m, on in (("SWING", pair.swing_enabled), ("SCALP", pair.scalp_enabled)) if on]
            check_mode = scan_modes[-1]

            # Weekend Check: Skip FOREX and COMMODITIES when markets are closed, keep CRYPTO 24/7
            if not is_symbol_trading_open(symbol, pair.asset_class, now):
                if symbol in self.pair_schedules:
                    self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                    self.pair_schedules[symbol]["last_decision"] = "WEEKEND_CLOSED"
                    self.pair_schedules[symbol]["status"] = "WEEKEND_CLOSED"
                logger.debug(f"Skipping scan for {symbol} ({pair.asset_class}): Market closed for weekend.")
                return None

            # Pair x Session Compatibility Matrix Gate (Blocks toxic Asian Gold, US Data GBP, Post-Pit Oil)
            from backend.app.core.instruments import check_session_compatibility
            sess_by_mode = {
                m: check_session_compatibility(symbol, mode=m, ref_time_utc=now) for m in ("SWING", "SCALP")
            }
            sess_compat = sess_by_mode[check_mode]
            # A manual scan may look at a paused session, never at a pair no order can ever pass for
            if not bypass_circuit_breaker or sess_compat.get("disabled"):
                scan_modes = [m for m in scan_modes if sess_by_mode[m].get("allowed", True)]
            if not scan_modes:
                if symbol in self.pair_schedules:
                    self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                    self.pair_schedules[symbol]["last_decision"] = "SESSION_BLOCKED"
                    self.pair_schedules[symbol]["status"] = sess_compat.get("status_label", "PAUSED · TOXIC SESSION")
                logger.info(f"Session Matrix skipped {symbol}: {sess_compat.get('reason')}")
                # PROBATION/SHADOW still evaluate on each bar close even when Gemini is session-paused.
                try:
                    from backend.app.strategy_factory.promotion_manager import promotion_manager as _promo_mgr

                    _radar_tfs: Dict[str, Any] = dict(custom_timeframe_dfs or {})
                    for _tf_k in ("M15", "H1", "H4"):
                        if _radar_tfs.get(_tf_k) is None:
                            _radar_tfs[_tf_k] = await market_packet_compiler.fetch_timeframe_bars(symbol, _tf_k)
                    async with self._get_symbol_lock(symbol):
                        await _promo_mgr.evaluate_active_combinations_for_symbol(
                            db=db,
                            symbol=symbol,
                            timeframe_dfs=_radar_tfs,
                            spread_points=int(getattr(pair, "max_spread_points", 20) or 20),
                            htf_bias_consensus="NEUTRAL",
                            m15_atr_14=0.0,
                            exec_mode=exec_mode,
                            now_dt=now,
                        )
                except Exception as _combo_err:
                    logger.warning(f"Session-paused factory evaluation error for {symbol}: {_combo_err}")
                return None

            # 1. Strict 1-Position-Per-Symbol Lock (Zero Stacking, Zero Self-Hedging)
            if not bypass_circuit_breaker:
                lock_ok, lock_msg = self._check_symbol_open_position_lock(symbol, db)
                if not lock_ok:
                    if symbol in self.pair_schedules:
                        self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                        self.pair_schedules[symbol]["last_decision"] = "SKIP_POSITION_ALREADY_OPEN"
                        self.pair_schedules[symbol]["status"] = "POS_OPEN"
                    logger.info(f"Skipping scan for {symbol}: {lock_msg}")
                    return None

            # 2. Daily Drawdown Circuit Breaker
            if not bypass_circuit_breaker:
                cb_ok, cb_msg = self._check_daily_drawdown_circuit_breaker(db)
                if not cb_ok:
                    if symbol in self.pair_schedules:
                        self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                        self.pair_schedules[symbol]["last_decision"] = "CIRCUIT_BREAKER_ACTIVE"
                        self.pair_schedules[symbol]["status"] = "CIRCUIT_BREAKER"
                    logger.warning(f"Scan aborted for {symbol}: {cb_msg}")
                    return None

            # 3. Post-Exit Cooldown Gate
            if not bypass_circuit_breaker:
                cd_msg = "OK"
                ready_modes = []
                for _m in scan_modes:
                    _cd_ok, _cd_msg = self._check_post_exit_cooldown(symbol, _m, db)
                    if _cd_ok:
                        ready_modes.append(_m)
                    else:
                        cd_msg = _cd_msg
                scan_modes = ready_modes
                if not scan_modes:
                    if symbol in self.pair_schedules:
                        self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                        self.pair_schedules[symbol]["last_decision"] = "COOLDOWN_ACTIVE"
                        self.pair_schedules[symbol]["status"] = "COOLDOWN"
                    logger.info(f"Skipping scan for {symbol}: {cd_msg}")
                    return None

            # 4. Compile MarketPacket
            packet = await market_packet_compiler.compile_market_packet(
                symbol=symbol,
                timeframe_dfs=custom_timeframe_dfs,
                db=db,
            )

            # 4b. Compute M15-Swing-Based Short-Horizon Targets (Phase 1.2)
            fetched_df_m15 = None
            fetched_df_m1 = None
            fetched_df_h1 = None
            fetched_df_h4 = None
            fetched_df_d1 = None
            targets_for = None
            check_mode = scan_modes[0]
            _htf_state = (getattr(packet, "htf_bias_consensus", None) or {}) if packet else {}
            from backend.app.ai_brain.swing_structure_engine import compute_short_horizon_targets, consensus_for_mode
            try:
                from backend.app.core.instruments import get_symbol_spec as _get_spec

                htf_cons = _htf_state.get("consensus", "NEUTRAL")
                cand_dir = "SELL" if htf_cons == "BEARISH" else (
                    "BUY" if htf_cons == "BULLISH" else (
                        "SELL" if (packet and (packet.swing_bias_h4_d1 == "BEARISH" or packet.scalp_bias_m15_h1 == "BEARISH")) else "BUY"
                    )
                )

                ref_entry = float((packet.ask if cand_dir == "BUY" else packet.bid) if packet else 0.0)
                tfs_src = custom_timeframe_dfs or {}
                df_m15 = tfs_src.get("M15")
                if df_m15 is None:
                    df_m15 = await market_packet_compiler.fetch_timeframe_bars(symbol, "M15")
                fetched_df_m15 = df_m15
                df_m1 = tfs_src.get("M1")
                if df_m1 is None:
                    df_m1 = await market_packet_compiler.fetch_timeframe_bars(symbol, "M1")
                fetched_df_m1 = df_m1
                df_h1 = tfs_src.get("H1")
                if df_h1 is None:
                    df_h1 = await market_packet_compiler.fetch_timeframe_bars(symbol, "H1")
                fetched_df_h1 = df_h1
                df_h4 = tfs_src.get("H4")
                if df_h4 is None:
                    df_h4 = await market_packet_compiler.fetch_timeframe_bars(symbol, "H4")
                fetched_df_h4 = df_h4
                df_d1 = tfs_src.get("D1")
                if df_d1 is None:
                    df_d1 = await market_packet_compiler.fetch_timeframe_bars(symbol, "D1")
                fetched_df_d1 = df_d1

                cap_mult_n = float(getattr(st, "m15_tp2_atr_cap_mult", 6.0) or 6.0) if st else 6.0
                sp_price = abs(float(packet.ask) - float(packet.bid)) if (packet and packet.ask > packet.bid > 0) else 0.0

                def targets_for(t_mode: str, t_dir: str, t_entry: float) -> Dict[str, Any]:
                    return compute_short_horizon_targets(
                        symbol=symbol,
                        direction=t_dir,
                        entry=t_entry,
                        mode=t_mode,
                        df_m15=df_m15,
                        df_m1=df_m1,
                        df_trigger=df_m15,
                        df_h1=df_h1,
                        df_h4=df_h4,
                        df_d1=df_d1,
                        exclude_forming=True,
                        spread_price=sp_price,
                        max_atr_mult_n=cap_mult_n,
                        sl_mode=getattr(st, f"sl_mode_{t_mode.lower()}", None) or "M15_STRUCTURE",
                    )

                if ref_entry > 0:
                    targets_by_mode = {m: targets_for(m, cand_dir, ref_entry) for m in scan_modes}
                    _bar_t = df_m15.iloc[-2]["time"] if df_m15 is not None and len(df_m15) >= 2 and "time" in df_m15.columns else None
                    check_mode = self.select_scan_mode(
                        scan_modes, _htf_state, targets_by_mode, getattr(packet, "candidate_signals", None), _bar_t
                    )
                    sh_targets = targets_by_mode[check_mode]
                    target_mode = check_mode
                    if packet is not None:
                        packet.short_horizon_targets = sh_targets
                    if sh_targets.get("was_adr_clamped"):
                        spec_obj = _get_spec(symbol)
                        max_dist = getattr(spec_obj, "max_tp_price_distance", 0.0) if spec_obj else 0.0
                        logger.info(
                            f"[{symbol}] M15 Short-Horizon {target_mode} TP2 clamped "
                            f"(max_tp_price_distance={max_dist}, hard_ceiling={sh_targets.get('hard_ceiling_dist')}, "
                            f"TP1={sh_targets.get('candidate_tp1')}, TP2={sh_targets.get('candidate_tp2')})"
                        )
            except Exception as sh_err:
                logger.debug(f"Short-horizon target pre-compute note for {symbol}: {sh_err}")

            sess_compat = sess_by_mode[check_mode]
            _mode_cons = consensus_for_mode(_htf_state, check_mode)
            if packet is not None:
                packet.scan_mode = check_mode

            # 4c. Evaluate Promoted Phase 4/5 Factory Combinations (SHADOW -> log only; DEMO/LIVE -> GateChain + RiskGovernor)
            try:
                from backend.app.strategy_factory.promotion_manager import promotion_manager as _promo_mgr

                _radar_tfs: Dict[str, Any] = dict(custom_timeframe_dfs or {})
                for _tf_k, _tf_df in (
                    ("M1", fetched_df_m1),
                    ("M15", fetched_df_m15),
                    ("H1", fetched_df_h1),
                    ("H4", fetched_df_h4),
                    ("D1", fetched_df_d1),
                ):
                    if _tf_k not in _radar_tfs and _tf_df is not None:
                        _radar_tfs[_tf_k] = _tf_df

                # Swing-target strategies look back further than the default 150 bars
                if not custom_timeframe_dfs:
                    for _tf_k in _promo_mgr.active_signal_timeframes(db, symbol):
                        _deep = await market_packet_compiler.fetch_timeframe_bars(symbol, _tf_k, count=400)
                        if _deep is not None and len(_deep) > 0:
                            _radar_tfs[_tf_k] = _deep

                _pkt_spread = int(getattr(packet, "spread_points", 20) or 20) if packet else 20
                _pkt_htf = (getattr(packet, "htf_bias_consensus", None) or {}).get("consensus", "NEUTRAL") if packet else "NEUTRAL"
                _pkt_atr = 0.0
                if packet and hasattr(packet, "timeframe_breakdown"):
                    _m15_bd = (packet.timeframe_breakdown or {}).get("M15")
                    if isinstance(_m15_bd, dict) and _m15_bd.get("atr14"):
                        _pkt_atr = float(_m15_bd["atr14"])

                # Same per-symbol lock as the Gemini/M1 dispatch paths, so a factory order and a
                # Gemini order can never both pass the 1-position check on one pair concurrently.
                async with self._get_symbol_lock(symbol):
                    _combo_outcomes = await _promo_mgr.evaluate_active_combinations_for_symbol(
                        db=db,
                        symbol=symbol,
                        timeframe_dfs=_radar_tfs,
                        spread_points=_pkt_spread,
                        htf_bias_consensus=_pkt_htf,
                        m15_atr_14=_pkt_atr,
                        exec_mode=exec_mode,
                        now_dt=now,
                    )
                if _combo_outcomes:
                    if symbol in self.pair_schedules:
                        self.pair_schedules[symbol]["last_combination_signals"] = _combo_outcomes
                    logger.info(
                        f"[FACTORY_RADAR] {symbol}: evaluated {len(_combo_outcomes)} active combination signal(s): "
                        + ", ".join(
                            f"#{o.get('combination_id')}({o.get('lifecycle_status')})->{o.get('status')}"
                            for o in _combo_outcomes
                        )
                    )
            except Exception as _combo_err:
                logger.warning(f"Active factory combination evaluation error for {symbol}: {_combo_err}")

            # 5. Candle-Close Execution Gate (Phase 1.3: M15 close for Stage A plan refresh)
            exec_tf = getattr(st, "structure_tf", "M15") or "M15"
            candle_time = None
            if custom_timeframe_dfs and exec_tf in custom_timeframe_dfs:
                c_df = custom_timeframe_dfs[exec_tf]
                if len(c_df) >= 2:
                    candle_time = c_df.iloc[-2]["time"]
            elif fetched_df_m15 is not None and len(fetched_df_m15) >= 2 and "time" in fetched_df_m15.columns:
                candle_time = fetched_df_m15.iloc[-2]["time"]
            elif packet and hasattr(packet, "timestamp_utc"):
                candle_time = packet.timestamp_utc

            if not bypass_circuit_breaker:
                gate_ok, gate_msg = self._check_candle_close_gate(symbol, check_mode, exec_tf, candle_time)
                if not gate_ok:
                    if symbol in self.pair_schedules:
                        self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                        self.pair_schedules[symbol]["last_decision"] = "SKIP_CANDLE_ALREADY_SCANNED"
                        self.pair_schedules[symbol]["status"] = "WAITING_CANDLE"
                    logger.debug(f"Skipping scan for {symbol}: {gate_msg}")
                    return None

            if candle_time is not None:
                self._last_scanned_candle_time[(symbol.rstrip("#").upper(), check_mode.upper(), exec_tf.upper())] = candle_time

            # Phase 6.4 + Token-Saving Pre-Gemini Gates (Gates 1-2, <0.3 ATR delta, daily radar budget)
            _cur_bid = float(getattr(packet, "bid", 0.0) or 0.0) if packet else 0.0
            _cur_atr = float(getattr(packet, "atr14", 0.0) or 0.0) if packet else 0.0
            if _cur_atr <= 0 and packet and hasattr(packet, "timeframe_breakdown"):
                _m15_b = (packet.timeframe_breakdown or {}).get("M15")
                if isinstance(_m15_b, dict) and _m15_b.get("atr14"):
                    _cur_atr = float(_m15_b["atr14"])

            _has_armed_plan = False
            try:
                _clean_s = symbol.rstrip("#")
                _armed_row = (
                    db.query(TradePlan.id)
                    .filter(
                        (TradePlan.symbol == symbol)
                        | (TradePlan.symbol == _clean_s)
                        | (TradePlan.symbol == f"{_clean_s}#"),
                        TradePlan.status == "ARMED",
                    )
                    .first()
                )
                _has_armed_plan = _armed_row is not None
            except Exception:
                _has_armed_plan = False

            if not bypass_circuit_breaker:
                # 5a. Local Gates 1-2 BEFORE any Gemini call
                _pre_ok, _pre_reason = self.check_pre_gemini_gates(symbol, packet, now)
                if not _pre_ok:
                    self._gemini_counters["skipped_pre_gates"] = self._gemini_counters.get("skipped_pre_gates", 0) + 1
                    if symbol in self.pair_schedules:
                        self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                        self.pair_schedules[symbol]["last_decision"] = f"WAIT_{_pre_reason}"
                        self.pair_schedules[symbol]["status"] = "PRE_GATE_SKIP"
                    logger.info(f"[PRE_GATE_SKIP] {symbol}: {_pre_reason}")
                    return None

                # 5b. Skip if price moved < 0.3 * ATR and no new M15 close (reuse last verdict)
                _delta_skip, _delta_reason = self.check_price_delta_skip(symbol, _cur_bid, _cur_atr, candle_time)
                if _delta_skip:
                    self._gemini_counters["skipped_low_delta"] = self._gemini_counters.get("skipped_low_delta", 0) + 1
                    if symbol in self.pair_schedules:
                        self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                        self.pair_schedules[symbol]["last_decision"] = "REUSE_LAST_VERDICT"
                        self.pair_schedules[symbol]["status"] = "LOW_DELTA_SKIP"
                    logger.info(f"[GEMINI_SKIP_LOW_DELTA] {symbol}: {_delta_reason}")
                    return None

                # 5c. Daily radar token budget (default 1.5M); when hit, only rescan pairs with ARMED plans
                try:
                    from backend.app.ai_brain.usage_tracker import get_daily_radar_tokens
                    _radar_budget = int(getattr(st, "radar_daily_token_budget", 1500000) or 1500000) if st else 1500000
                    _radar_used = get_daily_radar_tokens(db=db)
                    if _radar_used >= _radar_budget and not _has_armed_plan:
                        self._gemini_counters["skipped_budget"] = self._gemini_counters.get("skipped_budget", 0) + 1
                        if symbol in self.pair_schedules:
                            self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                            self.pair_schedules[symbol]["last_decision"] = "SKIP_RADAR_BUDGET"
                            self.pair_schedules[symbol]["status"] = "BUDGET_CAPPED"
                        logger.info(
                            f"[RADAR_BUDGET_SKIP] {symbol}: {_radar_used:,}/{_radar_budget:,} tokens used today and no ARMED plan."
                        )
                        return None
                except Exception as _bud_err:
                    logger.debug(f"Radar token budget check note: {_bud_err}")

                # 5d. Stage A plan cache & NEUTRAL HTF skip
                _sh_64 = getattr(packet, "short_horizon_targets", None) or {}
                _skip_gem, _skip_reason = self.check_gemini_skip_policy(
                    symbol=symbol,
                    m15_bar_time=candle_time,
                    htf_consensus=_mode_cons,
                    dealing_range_pct=_sh_64.get("dealing_range_pct"),
                    mode=check_mode,
                )
                if _skip_gem:
                    logger.info(f"[GEMINI_SKIP] {symbol}: {_skip_reason}")
                    return None

            # Release DB connection before async network calls (Gemini AI inference)
            if close_db and db:
                db.close()
                db = None

            # 6. Two-Tier Gemini Analysis: SCREEN first (unless ARMED plan or manual bypass), then DECISION
            if not bypass_circuit_breaker and not _has_armed_plan:
                self._gemini_counters["screen_calls"] = self._gemini_counters.get("screen_calls", 0) + 1
                screen_res = await gemini_supervisor.screen_pair(
                    packet=packet,
                    account_type=active_account,
                    db=db if not close_db else None,
                    call_purpose="SCREEN_SCAN",
                )
                if _cur_bid > 0 and candle_time is not None:
                    self._last_scan_price_state[symbol.rstrip("#").upper()] = (_cur_bid, candle_time)
                if not screen_res.get("setup_present"):
                    self._gemini_counters["skipped_screen_no_setup"] = (
                        self._gemini_counters.get("skipped_screen_no_setup", 0) + 1
                    )
                    if symbol in self.pair_schedules:
                        self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                        self.pair_schedules[symbol]["last_decision"] = (
                            f"WAIT_SCREEN({screen_res.get('bias', 'NEUTRAL')})"
                        )
                        self.pair_schedules[symbol]["status"] = "SCREEN_NO_SETUP"
                    logger.info(
                        f"[SCREEN_SKIP] {symbol}: bias={screen_res.get('bias')} setup_present=False "
                        f"zone={screen_res.get('zone')} (Decision model skipped)"
                    )
                    return None

            self._gemini_counters["total_calls"] += 1
            self._gemini_counters["decision_calls"] = self._gemini_counters.get("decision_calls", 0) + 1
            report = await gemini_supervisor.analyze_pair(
                packet=packet,
                account_type=active_account,
                db=db if not close_db else None,
            )
            if _cur_bid > 0 and candle_time is not None:
                self._last_scan_price_state[symbol.rstrip("#").upper()] = (_cur_bid, candle_time)
            if candle_time is not None and report is not None:
                self._stage_a_plan_cache[(symbol.rstrip("#").upper(), str(candle_time))] = int(getattr(report, "id", 0) or 0)
                if len(self._stage_a_plan_cache) > 500:
                    self._stage_a_plan_cache.clear()

            # Check for upcoming setup radar alert (Pre-Trigger Setup Radar)
            if report and (report.upcoming_setup_json or getattr(report, "readiness_pct", 0) >= 60 or report.decision == "PRE_TRIGGER"):
                try:
                    from backend.app.ai_brain.telegram_notifier import telegram_notifier
                    up = json.loads(report.upcoming_setup_json) if report.upcoming_setup_json else {}
                    t_zone = float(up.get("trigger_zone_price") or report.entry_price or (packet.bid if packet else 0.0))
                    inv_zone = float(up.get("invalidation_price") or report.stop_loss or (t_zone * 0.99))
                    if t_zone > 0:
                        t_cond = up.get("trigger_condition") or "Confluence zone tap & M5 FVG close"
                        readiness = getattr(report, "readiness_pct", 0) or up.get("readiness_pct") or 75
                        conf_factors = up.get("confluence_factors") or []
                        t_style = up.get("setup_mode") or up.get("trade_style") or ("SCALP" if "SCALP" in report.decision else "SWING")
                        dir_val = "BUY" if inv_zone < t_zone else "SELL"
                        if up.get("watch_bias"):
                            if "BULLISH" in up["watch_bias"]:
                                dir_val = "BUY"
                            elif "BEARISH" in up["watch_bias"]:
                                dir_val = "SELL"
                        asyncio.create_task(
                            telegram_notifier.notify_pre_trigger_setup(
                                symbol=symbol,
                                trade_style=t_style,
                                direction=dir_val,
                                trigger_zone_price=t_zone,
                                invalidation_price=inv_zone,
                                trigger_condition=t_cond,
                                readiness_pct=int(readiness),
                                confluence_factors=conf_factors,
                                thesis=report.thesis_text,
                            )
                        )
                except Exception as te:
                    logger.debug(f"Pre-trigger radar alert dispatch note for {symbol}: {te}")

            # Update in-memory schedule tracker
            if symbol in self.pair_schedules:
                self.pair_schedules[symbol]["last_scan_ist"] = to_ist_str(now)
                self.pair_schedules[symbol]["last_decision"] = report.decision
                self.pair_schedules[symbol]["status"] = "IDLE"

            if report.decision == "WAIT" and not report.upcoming_setup_json:
                return report

            # Re-acquire DB connection for post-analysis routing
            if close_db and db is None:
                db = self._get_db()

            # [FIX] The Gemini call can take many seconds. Re-read execution mode AFTER it so a HALT,
            # kill-switch trip or switch to MONITOR during the call is honoured (previously the
            # pre-call snapshot was used and an AUTO order could still be sent after HALT).
            try:
                _st_fresh = db.query(AppSettings).populate_existing().filter_by(id=1).first()
                if _st_fresh is not None:
                    st = _st_fresh
                    exec_mode = _st_fresh.execution_mode
                    if not account_type:
                        active_account = _st_fresh.active_account_type or active_account
            except Exception as _mode_err:
                logger.debug(f"Execution mode refresh note: {_mode_err}")

            # 3. Route according to Execution Mode
            if exec_mode == "HALTED":
                return report

            if exec_mode == "MONITOR":
                logger.info(f"MONITOR Mode: Recorded analysis report #{report.id} for {symbol}. No broker orders.")
                r = db.query(GeminiAnalysisReport).filter_by(id=report.id).first()
                if r:
                    r.execution_status = "MONITOR_ONLY"
                    db.commit()
                return report

            # Phase 1.3 Stage A: Arm deterministic M1 TradePlan when Gemini outputs PRE_TRIGGER
            # OR when Gemini outputs WAIT with a valid directional pullback radar_setup (upcoming_setup_json).
            _raw_out_arm = (json.loads(report.raw_snapshot_json).get("output") if (report and report.raw_snapshot_json) else {}) or {}
            _up_d_arm = json.loads(report.upcoming_setup_json) if (report and report.upcoming_setup_json) else {}
            _watch_bias_arm = str(_up_d_arm.get("watch_bias") or "").upper()
            # A WAIT may only arm a plan with the trend and with real conviction: a 25%-confidence WAIT once armed a
            # counter-trend SELL that went straight to its stop.
            _has_directional_radar = bool(
                report
                and report.decision == "WAIT"
                and _watch_bias_arm == f"{_mode_cons}_WATCH"
                and float(report.confidence or 0.0) >= MIN_WAIT_RADAR_CONFIDENCE
                and _up_d_arm.get("trigger_zone_low")
                and _up_d_arm.get("trigger_zone_high")
                and (_up_d_arm.get("invalidation_price") or _up_d_arm.get("invalidation_level"))
            )
            if report and (report.decision == "PRE_TRIGGER" or _has_directional_radar) and exec_mode in ("AUTO", "COPILOT"):
                try:
                    raw_out = _raw_out_arm
                    up_d = _up_d_arm
                    z_low = raw_out.get("plan_zone_low") or up_d.get("trigger_zone_low")
                    z_high = raw_out.get("plan_zone_high") or up_d.get("trigger_zone_high")
                    p_inval = (
                        raw_out.get("plan_invalidation")
                        or up_d.get("invalidation_price")
                        or up_d.get("invalidation_level")
                        or (float(report.stop_loss) if report.stop_loss else None)
                    )
                    _raw_dir_u = str(raw_out.get("direction") or "").upper()
                    if _has_directional_radar and _raw_dir_u not in ("BUY", "SELL"):
                        p_dir = "BUY" if _watch_bias_arm == "BULLISH_WATCH" else "SELL"
                    elif _raw_dir_u in ("BUY", "SELL"):
                        p_dir = _raw_dir_u
                    else:
                        p_dir = "BUY" if (p_inval and z_low and float(p_inval) < float(z_low)) else "SELL"
                    _geom_ok = bool(
                        z_low and z_high and p_inval and p_dir in ("BUY", "SELL")
                        and (
                            (p_dir == "BUY" and float(p_inval) < min(float(z_low), float(z_high)))
                            or (p_dir == "SELL" and float(p_inval) > max(float(z_low), float(z_high)))
                        )
                    )
                    if _geom_ok:
                        ttl_m = int(raw_out.get("plan_ttl_minutes") or (180 if _has_directional_radar else 90))
                        plan_mode = check_mode  # targets, prompt and trend filter were all built for this mode
                        if plan_mode == "SWING":
                            ttl_m = max(ttl_m, 180 if _has_directional_radar else 60)
                        new_mid = (float(z_low) + float(z_high)) / 2.0
                        m15_atr_val = _cur_atr
                        existing_same = (
                            db.query(TradePlan)
                            .filter(
                                TradePlan.symbol == symbol,
                                TradePlan.mode == plan_mode,
                                TradePlan.direction == p_dir,
                                TradePlan.status == "ARMED",
                            )
                            .first()
                        )
                        keep_existing = False
                        if existing_same is not None:
                            old_mid = (float(existing_same.zone_low) + float(existing_same.zone_high)) / 2.0
                            if m15_atr_val <= 0 or abs(new_mid - old_mid) <= 0.5 * m15_atr_val:
                                logger.info(
                                    f"Keeping existing ARMED plan #{existing_same.id} for {symbol} {plan_mode} {p_dir} "
                                    f"(entry delta {abs(new_mid - old_mid):.5f} <= 0.5 ATR)"
                                )
                                keep_existing = True
                        if not keep_existing:
                            # Phase 2.2: Single ARMED plan per (symbol, mode) — mark prior ARMED plans SUPERSEDED
                            strategy_arbiter.supersede_armed_plans(
                                db=db,
                                symbol=symbol,
                                mode=plan_mode,
                                reason="Superseded by fresher M15 plan",
                            )
                            sh_json = json.dumps(getattr(packet, "short_horizon_targets", None) or {})
                            htf_c = _mode_cons
                            _cand_sl = report.stop_loss or (Decimal(str(up_d["planned_sl"])) if up_d.get("planned_sl") else None)
                            _cand_tp1 = report.tp1 or (Decimal(str(up_d["planned_tp1"])) if up_d.get("planned_tp1") else None)
                            _cand_tp2 = report.tp2 or (Decimal(str(up_d["planned_tp2"])) if up_d.get("planned_tp2") else None)
                            new_plan = TradePlan(
                                account_type=active_account.upper(),
                                symbol=symbol,
                                mode=plan_mode,
                                direction=p_dir,
                                status="ARMED",
                                zone_low=Decimal(str(min(float(z_low), float(z_high)))),
                                zone_high=Decimal(str(max(float(z_low), float(z_high)))),
                                invalidation_price=Decimal(str(float(p_inval))),
                                required_trigger_type=str(raw_out.get("required_m1_trigger_type") or "M1_ANY"),
                                candidate_sl=_cand_sl,
                                candidate_tp1=_cand_tp1,
                                candidate_tp2=_cand_tp2,
                                candidates_json=sh_json,
                                htf_bias_consensus=htf_c,
                                setup_archetype=str(raw_out.get("setup_archetype") or "NONE"),
                                confidence=report.confidence or Decimal("0.75"),
                                report_id=report.id,
                                ttl_minutes=ttl_m,
                                armed_at_utc=now,
                                expires_at_utc=now + timedelta(minutes=ttl_m),
                                thesis_text=report.thesis_text,
                            )
                            db.add(new_plan)
                            db.commit()
                            logger.info(
                                f"Armed M1 TradePlan #{new_plan.id} for {symbol} ({plan_mode} {p_dir} "
                                f"zone [{z_low}, {z_high}], src={'RADAR_WAIT' if _has_directional_radar else 'PRE_TRIGGER'})."
                            )
                except Exception as plan_err:
                    logger.warning(f"TradePlan arming note for {symbol}: {plan_err}")

            if report and report.decision == "WAIT":
                return report

            # Candidate trade approved for execution or staging (Phase 2 Signal Bus -> Arbiter -> Lock -> GateChain -> OrderExecutor)
            if report.decision.startswith("EXECUTE") or report.decision in ("PLACE_LIMIT", "STAGE_PENDING"):
                mode = check_mode  # the scan's horizon; a mode label in the model output cannot switch rule sets

                entry = float(report.entry_price) if report.entry_price else packet.bid
                sl = float(report.stop_loss) if report.stop_loss else 0.0
                tp1 = float(report.tp1) if report.tp1 else 0.0
                tp2 = float(report.tp2) if report.tp2 else 0.0
                direction = "BUY" if sl < entry else "SELL"

                _htf_c = consensus_for_mode(_htf_state, mode)
                _sh_t = getattr(packet, "short_horizon_targets", None) or {}
                bar_time_str = str(candle_time) if candle_time is not None else now.isoformat()

                # Build normalized SignalCandidates from Gemini plan + assigned sandbox strategies
                bus_candidates = [
                    SignalCandidate(
                        symbol=symbol,
                        mode=mode,
                        direction=direction,
                        source="GEMINI_PLAN",
                        strategy_id=None,
                        strategy_name="Gemini Stage-A Plan",
                        timeframe=exec_tf,
                        bar_time=bar_time_str,
                        entry=entry,
                        sl=sl,
                        tp1=tp1,
                        tp2=tp2,
                        score=float(getattr(report, "confidence", 0.75) or 0.75),
                        confidence=float(getattr(report, "confidence", 0.75) or 0.75),
                        reason=report.thesis_text or "",
                    )
                ]
                cand_sigs = getattr(packet, "candidate_signals", None) or {}
                for sig_key, sig_mode_def in (("scalp_signal", "SCALP"), ("swing_signal", "SWING")):
                    s_obj = cand_sigs.get(sig_key)
                    if isinstance(s_obj, dict) and s_obj.get("signal") in ("BUY", "SELL"):
                        bus_candidates.append(
                            SignalCandidate(
                                symbol=symbol,
                                mode=str(s_obj.get("mode") or sig_mode_def).upper(),
                                direction=str(s_obj["signal"]).upper(),
                                source="SANDBOX_STRATEGY",
                                strategy_id=s_obj.get("strategy_id"),
                                strategy_name=str(s_obj.get("strategy_name") or sig_key),
                                timeframe="M15" if sig_mode_def == "SCALP" else "H1",
                                bar_time=bar_time_str,
                                entry=float(s_obj.get("entry") or entry),
                                sl=float(s_obj.get("sl") or 0.0),
                                tp1=float(s_obj.get("tp1") or 0.0),
                                tp2=float(s_obj.get("tp2") or 0.0),
                                score=0.65,
                                confidence=0.65,
                                reason=str(s_obj.get("reason") or ""),
                            )
                        )

                # Resolve active swing direction (from open swing trades or armed swing plans on this symbol)
                base_sym_u = symbol.rstrip("#").upper()
                active_swing_dir = None
                for t_sw in db.query(TradeLedger).filter(
                    TradeLedger.status.in_(["OPEN", "PARTIAL_TP1", "PENDING"]),
                    TradeLedger.mode == "SWING",
                    TradeLedger.account_type != "PAPER",
                ).all():
                    if t_sw.symbol.rstrip("#").upper() == base_sym_u:
                        active_swing_dir = t_sw.direction
                        break
                if active_swing_dir is None:
                    for p_sw in db.query(TradePlan).filter_by(status="ARMED", mode="SWING").all():
                        if p_sw.symbol.rstrip("#").upper() == base_sym_u:
                            active_swing_dir = p_sw.direction
                            break

                arb_policy = str(getattr(st, "scalp_swing_policy", "SWING_OWNS_DIRECTION") or "SWING_OWNS_DIRECTION")
                arb_dedupe = int(getattr(st, "arbiter_dedupe_bars", 2) or 2)
                arb_margin = float(getattr(st, "arbiter_conflict_margin", 0.20) or 0.20)
                arb_decision = strategy_arbiter.arbitrate(
                    candidates=bus_candidates,
                    htf_consensus=_htf_c,
                    short_horizon_targets=(
                        (lambda c: targets_for(c.mode, c.direction, c.entry) if c.entry > 0 else None)
                        if targets_for else _sh_t
                    ),
                    active_swing_direction=active_swing_dir,
                    scalp_swing_policy=arb_policy,
                    dedupe_window_bars=arb_dedupe,
                    conflict_score_margin=arb_margin,
                    db=db,
                    bar_time=bar_time_str,
                )
                if arb_decision.decision != "PROCEED" or arb_decision.selected is None:
                    logger.info(f"StrategyArbiter returned WAIT for {symbol}: {arb_decision.reason}")
                    report.execution_status = "ARBITER_CONFLICT_WAIT" if arb_decision.conflict_detected else "ARBITER_WAIT"
                    report.thesis_text = f"{report.thesis_text or ''} | [ARBITER] {arb_decision.reason}"
                    r = db.query(GeminiAnalysisReport).filter_by(id=report.id).first()
                    if r:
                        r.execution_status = report.execution_status
                        r.thesis_text = report.thesis_text
                    db.commit()
                    return report

                sel = arb_decision.selected
                mode = sel.mode
                _htf_c = consensus_for_mode(_htf_state, mode)
                direction = sel.direction
                entry = sel.entry
                sl = sel.sl
                tp1 = sel.tp1
                tp2 = sel.tp2
                magic = 1001 if mode == "SCALP" else 2001

                from backend.app.core.risk_governor import resolve_trade_risk_pct
                risk_pct = resolve_trade_risk_pct(
                    mode,
                    st=st,
                    pair_risk_pct=float(pair.risk_pct_scalp if mode == "SCALP" else pair.risk_pct_swing),
                )
                # Phase 3.6: Bounded adaptive risk multiplier in [0.25, 1.0] (ONLY reduces risk, never increases)
                if getattr(st, "adaptive_risk_enabled", True):
                    try:
                        from backend.app.ai_brain.learning.scorecard_engine import get_cell_risk_multiplier
                        _cell = get_cell_risk_multiplier(
                            db,
                            symbol=symbol,
                            mode=mode,
                            session=infer_session_tag(now),
                            direction=direction,
                            strategy_id=arb_decision.strategy_ids[0] if arb_decision.strategy_ids else None,
                        )
                        if _cell.get("paused"):
                            logger.warning(f"Scorecard cell PAUSED for {symbol} {mode} {direction}; logging shadow blocked setup.")
                            from backend.app.ai_brain.learning.feature_store import record_trade_feature
                            record_trade_feature(
                                db=db, symbol=symbol, mode=mode, direction=direction,
                                source="BLOCKED", status="BLOCKED",
                                entry_price=entry, sl=sl, tp1=tp1, tp2=tp2,
                                strategy_ids=arb_decision.strategy_ids, signal_source=sel.source,
                                blocked_by_gate="SCORECARD_PAUSED",
                                arbiter_decision=arb_decision.to_dict(),
                                features={"htf_consensus": _htf_c},
                                commit=True,
                            )
                            report.execution_status = "SCORECARD_PAUSED"
                            db.commit()
                            return report
                        _mult = max(0.25, min(1.0, float(_cell.get("multiplier", 1.0))))
                        risk_pct = round(risk_pct * _mult, 4)
                    except Exception as _ar_err:
                        logger.debug(f"Adaptive risk note on {symbol}: {_ar_err}")
                digits = int(pair.digits) if pair and pair.digits else 2
                spread_price = (
                    (packet.ask - packet.bid)
                    if (packet and packet.ask > 0 and packet.bid > 0)
                    else (packet.spread_points * get_point_size(symbol, digits=digits))
                )
                atr14 = 0.0
                if packet:
                    m15 = packet.timeframe_breakdown.get("M15") if hasattr(packet, "timeframe_breakdown") else None
                    if m15 and isinstance(m15, dict) and m15.get("atr14"):
                        atr14 = float(m15["atr14"])
                if atr14 <= 0:
                    atr14 = get_atr_fallback(symbol)

                # [FIX] The HTF counter-trend lock used to run ONLY when custom_timeframe_dfs were supplied
                # (tests / manual payloads), so autonomous live scans never enforced it while the audit trail
                # claimed "HTF_LOCK" passed. It now always runs, using the H4/H2/H1 consensus by default.
                _htf_bias_for_gate = _htf_c
                _check_htf_gate = True
                if custom_timeframe_dfs:
                    from backend.app.ai_brain.swing_structure_engine import evaluate_htf_directional_lock

                    htf_key = "H4" if mode.upper() == "SWING" else "H1"
                    # [FIX] `df_a or df_b` raises "truth value of a DataFrame is ambiguous"
                    htf_df = custom_timeframe_dfs.get(htf_key)
                    if htf_df is None:
                        htf_df = custom_timeframe_dfs.get("H1")
                    h4_df = custom_timeframe_dfs.get("H4")
                    if htf_df is not None and len(htf_df) >= 55:
                        htf_res = evaluate_htf_directional_lock(
                            htf_df,
                            mode=mode,
                            exclude_forming=True,
                            df_h4=h4_df,
                            symbol=symbol,
                        )
                        _htf_bias_for_gate = htf_res["htf_bias"]
                        _check_htf_gate = True

                scan_caps = GateCapabilities.for_live_scan()
                scan_caps.check_htf_counter_trend = _check_htf_gate
                try:
                    _raw_out_arch = (json.loads(report.raw_snapshot_json).get("output") if report.raw_snapshot_json else {}) or {}
                    _setup_arch = str(_raw_out_arch.get("setup_archetype") or "NONE")
                except Exception:
                    _setup_arch = "NONE"

                cand = TradeCandidate(
                    symbol=symbol,
                    mode=mode,
                    direction=direction,
                    entry=entry,
                    sl=sl,
                    tp1=tp1,
                    tp2=tp2,
                    spread_points=int(packet.spread_points if packet else 0),
                    spread_price=spread_price,
                    m15_atr_14=atr14,
                    htf_consensus=_htf_c,
                    htf_bias=_htf_bias_for_gate,
                    setup_archetype=_setup_arch,
                    asset_class=getattr(pair, "asset_class", "FOREX"),
                    digits=digits,
                    max_spread_points=pair.max_spread_points,
                    risk_pct=risk_pct,
                    account_type=active_account,
                    source=sel.source,
                    ref_time_utc=now_utc(),
                    context={
                        "adr_used_pct": float(_sh_t.get("adr_used_pct", 0.0) or 0.0),
                        "dealing_range_pct": float(_sh_t.get("dealing_range_pct", 50.0) or 50.0),
                        "h1_structure": _htf_state.get("h1_structure"),
                    },
                )

                idem_key = f"report:{report.id}:{mode}" if getattr(report, "id", None) else f"sig:{sel.signal_id}"
                async with self._get_symbol_lock(symbol):
                    if self._has_idempotency_key(db, idem_key):
                        logger.warning(f"Duplicate idempotency_key '{idem_key}' on {symbol}; skipping dispatch.")
                        return report

                    gate_res = gate_chain.evaluate(
                        candidate=cand,
                        capabilities=scan_caps,
                        db=db,
                        pair=pair,
                        settings_row=st,
                        open_position_checker=self._check_symbol_open_position_lock,
                        # [FIX] Re-check breaker & cooldown at dispatch time. Manual "Scan now"/"Scan all"
                        # (bypass_circuit_breaker=True) previously skipped them entirely and could open
                        # AUTO trades after the daily drawdown breaker had tripped.
                        circuit_breaker_checker=self._check_daily_drawdown_circuit_breaker,
                        cooldown_checker=self._check_post_exit_cooldown,
                        portfolio_cap_checker=self._check_portfolio_and_correlation_caps,
                        min_atr_mult_override=float(sess_by_mode[mode].get("min_atr_mult", 1.2)),
                    )
                    if not gate_res.allowed:
                        logger.warning(f"GateChain ({gate_res.gate_name}) rejected setup on {symbol}: {gate_res.primary_reason}")
                        try:
                            from backend.app.ai_brain.learning.feature_store import record_trade_feature
                            from backend.app.ai_brain.learning.lifecycle_manager import evaluate_shadow_rules

                            shadow_hits = evaluate_shadow_rules(db, symbol, mode, gate_res.context or {})
                            record_trade_feature(
                                db=db,
                                symbol=symbol,
                                mode=mode,
                                direction=direction,
                                source="BLOCKED",
                                status="BLOCKED",
                                entry_price=entry,
                                sl=sl,
                                tp1=tp1,
                                tp2=tp2,
                                strategy_ids=arb_decision.strategy_ids,
                                signal_source=sel.source,
                                blocked_by_gate=gate_res.gate_name,
                                blocked_by_rule_code=(gate_res.rule_hits[0]["rule_code"] if gate_res.rule_hits else None),
                                shadow_rule_hits=shadow_hits,
                                arbiter_decision=arb_decision.to_dict(),
                                gate_result=gate_res.to_summary_dict(),
                                features={**(gate_res.context or {}), "m15_atr_14": atr14, "htf_consensus": _htf_c},
                                commit=False,
                            )
                        except Exception as _tf_err:
                            logger.debug(f"Blocked feature logging note: {_tf_err}")

                        if gate_res.status_code not in ("SPREAD_REJECTED", "ZERO_NAKED_REJECTED"):
                            report.execution_status = gate_res.status_code
                            if gate_res.gate_name == "LEARNED_RULE":
                                report.thesis_text = f"{report.thesis_text or ''} | [RULE FILTER] {gate_res.primary_reason}"
                            elif gate_res.gate_name == "HTF_COUNTER_TREND":
                                report.thesis_text = f"{report.thesis_text or ''} | [{gate_res.primary_reason}]"
                            elif gate_res.gate_name == "FRIDAY_GAP_GUARD":
                                report.thesis_text = f"{report.thesis_text or ''} | [FRIDAY GAP GUARD] {gate_res.primary_reason}"
                            elif gate_res.gate_name == "RISK_ENGINE":
                                report.thesis_text = f"Rejected by Risk Engine: {gate_res.primary_reason}"
                            else:
                                report.thesis_text = f"Rejected: {gate_res.primary_reason}"
                            r = db.query(GeminiAnalysisReport).filter_by(id=report.id).first()
                            if r:
                                r.execution_status = report.execution_status
                                r.thesis_text = report.thesis_text
                        db.commit()
                        return report

                    # Phase 3.6: live_edge_gate check before LIVE AUTO execution
                    if exec_mode == "AUTO" and active_account.upper() == "LIVE":
                        from backend.app.ai_brain.learning.scorecard_engine import check_live_edge_gate
                        edge_chk = check_live_edge_gate(db, account_type=active_account, execution_mode=exec_mode)
                        if not edge_chk["allowed"]:
                            logger.warning(f"LiveEdgeGate blocked LIVE AUTO on {symbol}: {edge_chk['reason']}")
                            report.execution_status = "LIVE_EDGE_GATE_BLOCKED"
                            report.thesis_text = f"{report.thesis_text or ''} | {edge_chk['reason']}"
                            r = db.query(GeminiAnalysisReport).filter_by(id=report.id).first()
                            if r:
                                r.execution_status = report.execution_status
                                r.thesis_text = report.thesis_text
                            db.commit()
                            return report

                    lots = gate_res.computed_lots

                    # Route by execution_mode (Phase 0.4: AUTO vs COPILOT; MONITOR/HALTED handled above)
                    if exec_mode == "COPILOT":
                        await self._stage_copilot_setup(
                            report=report,
                            symbol=symbol,
                            mode=mode,
                            magic=magic,
                            direction=direction,
                            lots=lots,
                            entry=entry,
                            sl=sl,
                            tp1=tp1,
                            tp2=tp2,
                            account_type=active_account,
                            db=db,
                            idempotency_key=idem_key,
                            strategy_ids=arb_decision.strategy_ids,
                            signal_source=sel.source,
                            arbiter_decision=arb_decision.to_dict(),
                            gate_result=gate_res.to_summary_dict(),
                        )
                    else:
                        await self._dispatch_auto_order(
                            report=report,
                            symbol=symbol,
                            mode=mode,
                            magic=magic,
                            direction=direction,
                            lots=lots,
                            entry=entry,
                            sl=sl,
                            tp1=tp1,
                            tp2=tp2,
                            account_type=active_account,
                            packet=packet,
                            db=db,
                            risk_pct_override=risk_pct,
                            is_limit_order=(report.decision == "PLACE_LIMIT"),
                            idempotency_key=idem_key,
                            strategy_ids=arb_decision.strategy_ids,
                            signal_source=sel.source,
                            arbiter_decision=arb_decision.to_dict(),
                            gate_result=gate_res.to_summary_dict(),
                            require_auto_mode=True,
                        )

            return report
        finally:
            if close_db and db:
                db.close()
                db = None

    def expire_stale_copilot_setups(self, db: Session) -> int:
        """Expire any PLANNED Copilot setups whose staging TTL has elapsed."""
        now = now_utc()
        st = db.query(AppSettings).filter_by(id=1).first()
        default_ttl_min = int(getattr(st, "copilot_staging_ttl_min", 30) or 30)
        planned = db.query(TradeLedger).filter_by(status="PLANNED").all()
        expired_count = 0
        for t in planned:
            exp_at = getattr(t, "staged_expires_at_utc", None)
            if exp_at is None and t.opened_at_utc is not None:
                exp_at = t.opened_at_utc + timedelta(minutes=default_ttl_min)
            if exp_at is not None:
                if exp_at.tzinfo is None:
                    exp_at = exp_at.replace(tzinfo=timezone.utc)
                if now > exp_at:
                    t.status = "EXPIRED"
                    t.exit_reason = "STAGING_EXPIRED"
                    t.closed_at_utc = now
                    expired_count += 1
        if expired_count > 0:
            db.commit()
            logger.info(f"Expired {expired_count} stale PLANNED Copilot setup(s).")
        return expired_count

    async def _stage_copilot_setup(
        self,
        report: GeminiAnalysisReport,
        symbol: str,
        mode: str,
        magic: int,
        direction: str,
        lots: float,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float,
        account_type: str,
        db: Optional[Session] = None,
        idempotency_key: Optional[str] = None,
        strategy_ids: Optional[list] = None,
        signal_source: Optional[str] = None,
        arbiter_decision: Optional[Dict[str, Any]] = None,
        gate_result: Optional[Dict[str, Any]] = None,
    ) -> Optional[TradeLedger]:
        """Stage a PLANNED setup in TradeLedger with explicit expiry and wait for /approve or /reject."""
        close_db = False
        if db is None:
            db = self._get_db()
            close_db = True

        try:
            if idempotency_key and self._has_idempotency_key(db, idempotency_key):
                logger.warning(f"Duplicate COPILOT idempotency_key '{idempotency_key}' on {symbol}; skipping stage.")
                return db.query(TradeLedger).filter_by(idempotency_key=idempotency_key).first()

            now = now_utc()
            st = db.query(AppSettings).filter_by(id=1).first()
            ttl_min = int(getattr(st, "copilot_staging_ttl_min", 30) or 30)
            expires_at = now + timedelta(minutes=ttl_min)

            _audit_copilot = json.dumps({
                "stage": "COPILOT_STAGED",
                "recorded_at_utc": now.isoformat(),
                "idempotency_key": idempotency_key,
                "signal_source": signal_source or "GEMINI_PLAN",
                "strategy_ids": strategy_ids or [],
                "arbiter_decision": arbiter_decision,
                "gate_result": gate_result,
                "plan": {"symbol": symbol, "mode": mode, "direction": direction, "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "lots": lots},
                # [FIX] Record the gates that actually ran (was a hard-coded list that claimed every gate passed)
                "gates_passed": list((gate_result or {}).get("gates_passed") or []),
                "gemini_output": {"report_id": getattr(report, "id", None), "decision": getattr(report, "decision", None), "confidence": float(getattr(report, "confidence", 0.0) or 0.0), "thesis": report.thesis_text},
                "order_request": None,
                "order_response": {"status": "PLANNED", "expires_at_utc": expires_at.isoformat()},
            }, default=str)

            primary_strat_id = int(strategy_ids[0]) if strategy_ids else None
            trade = TradeLedger(
                account_type=account_type.upper(),
                position_id=0,
                order_ticket=0,
                symbol=symbol,
                magic_number=magic,
                mode=mode,
                direction=direction,
                status="PLANNED",
                entry_order_type="MARKET",
                strategy_id=primary_strat_id,
                idempotency_key=idempotency_key,
                strategy_ids_json=json.dumps(strategy_ids or []),
                signal_source=signal_source or "GEMINI_PLAN",
                arbiter_decision_json=json.dumps(arbiter_decision, default=str) if arbiter_decision else None,
                gate_result_json=json.dumps(gate_result, default=str) if gate_result else None,
                lots=Decimal(str(lots)),
                initial_lots=Decimal(str(lots)),
                entry_price=Decimal(str(entry)),
                sl=Decimal(str(sl)),
                initial_sl=Decimal(str(sl)),
                tp1=Decimal(str(tp1)),
                tp2=Decimal(str(tp2)),
                opened_at_utc=now,
                staged_expires_at_utc=expires_at,
                ai_analysis_summary=report.thesis_text,
                audit_trail_json=_audit_copilot,
            )
            db.add(trade)
            rep = db.query(GeminiAnalysisReport).filter_by(id=report.id).first()
            if rep:
                rep.execution_status = "PLANNED"
            report.execution_status = "PLANNED"
            db.commit()
            db.refresh(trade)

            try:
                await manager.broadcast({
                    "type": "COPILOT_SETUP_STAGED",
                    "trade_id": trade.id,
                    "symbol": symbol,
                    "mode": mode,
                    "direction": direction,
                    "lots": float(lots),
                    "entry_price": float(entry),
                    "sl": float(sl),
                    "tp1": float(tp1),
                    "tp2": float(tp2),
                    "expires_at_utc": expires_at.isoformat(),
                    "timestamp_ist": to_ist_str(now),
                })
            except Exception:
                pass
            return trade
        finally:
            if close_db and db:
                db.close()
                db = None

    async def _dispatch_auto_order(
        self,
        report: GeminiAnalysisReport,
        symbol: str,
        mode: str,
        magic: int,
        direction: str,
        lots: float,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float,
        account_type: str,
        packet: Optional[MarketPacket] = None,
        db: Optional[Session] = None,
        is_limit_order: bool = False,
        atr14_override: float = 0.0,
        idempotency_key: Optional[str] = None,
        strategy_ids: Optional[list] = None,
        signal_source: Optional[str] = None,
        arbiter_decision: Optional[Dict[str, Any]] = None,
        gate_result: Optional[Dict[str, Any]] = None,
        risk_pct_override: Optional[float] = None,
        require_auto_mode: bool = False,
    ) -> None:
        """
        Autonomous execution engine:
        1. Enforces idempotency_key check before touching MT5.
        2. Delegates order construction/send + Anti-Chase Drift Guard to OrderExecutor.
        3. Saves TradeLedger with attribution, arbiter_decision, gate_result, and hard SL/TP.
        """
        logger.info(f"AUTO Mode: Processing {direction} order for {symbol} ({lots} lots)...")

        if idempotency_key:
            check_db = db
            close_chk = False
            if check_db is None:
                check_db = self._get_db()
                close_chk = True
            try:
                if self._has_idempotency_key(check_db, idempotency_key):
                    logger.warning(f"Duplicate idempotency_key '{idempotency_key}' blocked before order dispatch.")
                    report.execution_status = "DUPLICATE_IDEMPOTENCY_KEY"
                    return
            finally:
                if close_chk and check_db:
                    check_db.close()

        # Calculate ATR(14) & detected patterns from packet (fallback via instruments SSOT)
        atr14 = 0.0
        patterns_json = "[]"
        if packet:
            m15 = packet.timeframe_breakdown.get("M15") if hasattr(packet, "timeframe_breakdown") else None
            if m15 and isinstance(m15, dict) and m15.get("atr14"):
                atr14 = float(m15["atr14"])
            if hasattr(packet, "detected_patterns") and packet.detected_patterns:
                patterns_json = json.dumps(packet.detected_patterns)

        if atr14 <= 0 and atr14_override and float(atr14_override) > 0:
            atr14 = float(atr14_override)
        if atr14 <= 0:
            atr14 = get_atr_fallback(symbol)

        exec_res = await order_executor.execute_auto_order(
            symbol=symbol,
            mode=mode,
            magic=magic,
            direction=direction,
            lots=lots,
            entry=entry,
            sl=sl,
            tp2=tp2,
            account_type=account_type,
            db=db,
            is_limit_order=is_limit_order,
            atr14=atr14,
            actor_runner=mt5_actor.run_position,
            risk_pct_override=risk_pct_override,
            idempotency_key=idempotency_key,
            tp1=tp1,
            require_auto_mode=require_auto_mode,
            signal_source=signal_source or "GEMINI_PLAN",
        )

        if not exec_res.ok:
            if exec_res.status == "MT5_OFFLINE":
                logger.warning(exec_res.message)
                close_abort_db = False
                abort_db = db
                if abort_db is None:
                    abort_db = self._get_db()
                    close_abort_db = True
                try:
                    rep = abort_db.query(GeminiAnalysisReport).filter_by(id=report.id).first()
                    if rep:
                        rep.execution_status = "MT5_OFFLINE"
                        abort_db.commit()
                    report.execution_status = "MT5_OFFLINE"
                finally:
                    if close_abort_db and abort_db:
                        abort_db.close()
            else:
                logger.error(exec_res.message)
            return

        ticket = exec_res.ticket
        fill_price = exec_res.fill_price
        final_sl = exec_res.final_sl
        final_tp = exec_res.final_tp
        lots = exec_res.lots
        is_limit_order = exec_res.is_limit_order
        is_paper_exec = exec_res.is_paper
        persisted_account_type = exec_res.account_type
        equity = exec_res.equity_used
        risk_pct = exec_res.risk_pct_used

        close_db = False
        if db is None:
            db = self._get_db()
            close_db = True

        status_val = "PENDING" if is_limit_order else "OPEN"
        entry_type_val = "LIMIT" if is_limit_order else "MARKET"

        try:
            _audit_auto = json.dumps({
                "stage": "AUTO_DISPATCH",
                "recorded_at_utc": now_utc().isoformat(),
                "idempotency_key": idempotency_key,
                "signal_source": signal_source or "GEMINI_PLAN",
                "strategy_ids": strategy_ids or [],
                "arbiter_decision": arbiter_decision,
                "gate_result": gate_result,
                "plan": {
                    "symbol": symbol,
                    "mode": mode,
                    "direction": direction,
                    "requested_entry": entry,
                    "fill_price": fill_price,
                    "sl": final_sl,
                    "tp1": tp1,
                    "tp2": final_tp,
                    "lots": lots,
                    "magic": magic,
                    "order_type": entry_type_val,
                },
                # [FIX] Record the gates that actually ran (was a hard-coded list that claimed every gate passed)
                "gates_passed": list((gate_result or {}).get("gates_passed") or []),
                "rule_checks": {"blocked": False},
                "gemini_output": {
                    "report_id": getattr(report, "id", None),
                    "decision": getattr(report, "decision", None),
                    "market_regime": getattr(report, "market_regime", None),
                    "confidence": float(getattr(report, "confidence", 0.0) or 0.0),
                    "thesis": getattr(report, "thesis_text", None),
                    "raw_snapshot": json.loads(report.raw_snapshot_json) if getattr(report, "raw_snapshot_json", None) else None,
                },
                "order_request": {
                    "symbol": symbol,
                    "direction": direction,
                    "lots": lots,
                    "entry": entry,
                    "sl": final_sl,
                    "tp": final_tp,
                    "is_limit": is_limit_order,
                },
                "order_response": {
                    "ticket": ticket,
                    "fill_price": fill_price,
                    "account_type": persisted_account_type,
                    "is_paper": is_paper_exec,
                    "status": status_val,
                },
            }, default=str)

            primary_strat_id = int(strategy_ids[0]) if strategy_ids else None
            trade = None
            if getattr(exec_res, "ledger_id", None) is not None:
                trade = db.query(TradeLedger).filter_by(id=exec_res.ledger_id).first()
            if trade is not None:
                trade.account_type = persisted_account_type
                trade.position_id = ticket
                trade.order_ticket = ticket
                trade.status = status_val
                trade.entry_order_type = entry_type_val
                trade.strategy_id = primary_strat_id
                if idempotency_key and not trade.idempotency_key:
                    trade.idempotency_key = idempotency_key
                trade.strategy_ids_json = json.dumps(strategy_ids or [])
                trade.signal_source = signal_source or "GEMINI_PLAN"
                trade.arbiter_decision_json = json.dumps(arbiter_decision, default=str) if arbiter_decision else None
                trade.gate_result_json = json.dumps(gate_result, default=str) if gate_result else None
                trade.detected_patterns_json = patterns_json
                trade.lots = Decimal(str(lots))
                trade.initial_lots = Decimal(str(lots))
                trade.entry_price = Decimal(str(fill_price))
                trade.sl = Decimal(str(final_sl))
                trade.initial_sl = Decimal(str(final_sl))
                trade.tp1 = Decimal(str(tp1))
                trade.tp2 = Decimal(str(final_tp))
                trade.ai_analysis_summary = report.thesis_text
                trade.audit_trail_json = _audit_auto
            else:
                trade = TradeLedger(
                    account_type=persisted_account_type,
                    position_id=ticket,
                    order_ticket=ticket,
                    symbol=symbol,
                    magic_number=magic,
                    mode=mode,
                    direction=direction,
                    status=status_val,
                    entry_order_type=entry_type_val,
                    strategy_id=primary_strat_id,
                    idempotency_key=idempotency_key or getattr(exec_res, "idempotency_key", None),
                    order_comment_hash=getattr(exec_res, "order_comment_hash", None),
                    strategy_ids_json=json.dumps(strategy_ids or []),
                    signal_source=signal_source or "GEMINI_PLAN",
                    arbiter_decision_json=json.dumps(arbiter_decision, default=str) if arbiter_decision else None,
                    gate_result_json=json.dumps(gate_result, default=str) if gate_result else None,
                    detected_patterns_json=patterns_json,
                    lots=Decimal(str(lots)),
                    initial_lots=Decimal(str(lots)),
                    entry_price=Decimal(str(fill_price)),
                    sl=Decimal(str(final_sl)),
                    initial_sl=Decimal(str(final_sl)),
                    tp1=Decimal(str(tp1)),
                    tp2=Decimal(str(final_tp)),
                    opened_at_utc=now_utc(),
                    ai_analysis_summary=report.thesis_text,
                    audit_trail_json=_audit_auto,
                )
                db.add(trade)

            rep = db.query(GeminiAnalysisReport).filter_by(id=report.id).first()
            exec_stat = (
                "PAPER_EXECUTED"
                if is_paper_exec
                else ("EXECUTED" if not is_limit_order else "PENDING_LIMIT")
            )
            if rep:
                rep.execution_status = exec_stat
            report.execution_status = exec_stat

            db.commit()
            trade_id = trade.id

            # Phase 3.1: Persist pre-entry feature vector + shadow rule hits for taken trade
            try:
                from backend.app.ai_brain.learning.feature_store import record_trade_feature
                from backend.app.ai_brain.learning.lifecycle_manager import evaluate_shadow_rules

                feat_ctx = (gate_result or {}).get("context") if isinstance(gate_result, dict) else {}
                feat_ctx = dict(feat_ctx or {})
                feat_ctx.setdefault("m15_atr_14", atr14)
                shadow_hits = evaluate_shadow_rules(db, symbol, mode, feat_ctx)
                record_trade_feature(
                    db=db,
                    symbol=symbol,
                    mode=mode,
                    direction=direction,
                    source="PAPER" if is_paper_exec else "LIVE",
                    status="TAKEN",
                    entry_price=fill_price,
                    sl=final_sl,
                    tp1=tp1,
                    tp2=final_tp,
                    trade_ledger_id=trade_id,
                    strategy_ids=strategy_ids,
                    signal_source=signal_source or "GEMINI_PLAN",
                    shadow_rule_hits=shadow_hits,
                    arbiter_decision=arbiter_decision,
                    gate_result=gate_result,
                    features=feat_ctx,
                    commit=True,
                )
            except Exception as _tf_err:
                logger.debug(f"Taken trade feature logging note: {_tf_err}")
        finally:
            if close_db and db:
                db.close()
                db = None

        # Broadcast WebSocket event
        if is_limit_order:
            await manager.broadcast({
                "type": "PENDING_ORDER_PLACED",
                "account_type": persisted_account_type,
                "trade_id": trade_id,
                "order_ticket": ticket,
                "symbol": symbol,
                "direction": direction,
                "order_type": f"{direction}_LIMIT",
                "price": fill_price,
                "sl": final_sl,
                "tp2": final_tp,
                "lots": lots,
                "timestamp_ist": to_ist_str(now_utc()),
            })
        else:
            await manager.broadcast({
                "type": "POSITION_OPENED",
                "account_type": persisted_account_type,
                "trade_id": trade_id,
                "symbol": symbol,
                "ticket": ticket,
                "direction": direction,
                "lots": lots,
                "entry_price": fill_price,
                "sl": final_sl,
                "tp2": final_tp,
            })

        # Send Rich Institutional Telegram Execution Alert (strictly skip for PAPER orders)
        if not is_paper_exec:
            try:
                from backend.app.ai_brain.telegram_notifier import telegram_notifier
                cash_r = float(equity * (risk_pct / 100.0))
                conf_val = float(report.confidence) if (report and report.confidence is not None) else 0.85
                ai_text = report.thesis_text if report else "Algorithmic confluence trigger verified."
                spread_pts = packet.spread_points if packet else 12
                asyncio.create_task(
                    telegram_notifier.notify_trade_executed(
                        ticket=ticket,
                        symbol=symbol,
                        mode=mode,
                        direction=direction,
                        lots=lots,
                        entry_price=fill_price,
                        sl=final_sl,
                        tp1=tp1,
                        tp2=final_tp,
                        cash_risk=cash_r,
                        risk_pct=risk_pct,
                        spread_points=spread_pts,
                        is_limit_order=is_limit_order,
                        order_type_str=f"{direction}_LIMIT" if is_limit_order else None,
                        confidence=conf_val,
                        ai_summary=ai_text,
                    )
                )
            except Exception as te:
                logger.debug(f"Execution Telegram alert note: {te}")

    async def validate_and_dispatch_plan(
        self,
        plan: TradePlan,
        entry_price: float,
        sl: float,
        tp1: float,
        tp2: float,
        spread_points: int,
        m15_atr_14: float,
        htf_bias_consensus: str,
        db: Session,
        target_meta: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Phase 1.3 + Phase 2.3 Reusable Deterministic Gate Chain + Serialized Idempotent Dispatch.
        Acquires per-symbol asyncio.Lock around idempotency check -> GateChain -> OrderExecutor -> TradeLedger.
        Zero Gemini Calls.
        """
        symbol = plan.symbol
        async with self._get_symbol_lock(symbol):
            now = now_utc()
            mode = (plan.mode or "SCALP").upper()
            direction = (plan.direction or "BUY").upper()
            magic = 1001 if mode == "SCALP" else 2001

            idem_key = idempotency_key or (
                f"plan:{plan.id}" if getattr(plan, "id", None) else f"plan:{symbol}:{mode}:{direction}:{round(entry_price, 5)}"
            )
            if self._has_idempotency_key(db, idem_key):
                return {
                    "dispatched": False,
                    "status": "DUPLICATE_IDEMPOTENCY_KEY",
                    "reason": f"Plan/signal '{idem_key}' has already been dispatched.",
                }

            st = db.query(AppSettings).filter_by(id=1).first()
            exec_mode = st.execution_mode if st else "MONITOR"
            active_account = plan.account_type or (st.active_account_type if st else "DEMO")

            if exec_mode == "HALTED":
                return {"dispatched": False, "status": "HALTED", "reason": "Execution mode is HALTED."}
            if exec_mode == "MONITOR":
                return {"dispatched": False, "status": "MONITOR_ONLY", "reason": "MONITOR mode records reports only."}

            pair = db.query(TradingPairBot).filter(
                (TradingPairBot.symbol == symbol) | (TradingPairBot.symbol == f"{symbol}#")
            ).first()
            if not pair:
                return {"dispatched": False, "status": "PAIR_NOT_FOUND", "reason": f"Pair {symbol} not found."}
            if not pair.enabled or (mode == "SCALP" and not pair.scalp_enabled) or (mode == "SWING" and not pair.swing_enabled):
                return {
                    "dispatched": False,
                    "status": "PAIR_DISABLED",
                    "reason": f"Pair {symbol} disabled for {mode} (enabled={pair.enabled}, scalp={pair.scalp_enabled}, swing={pair.swing_enabled}).",
                }

            # Resolve target metadata from explicit target_meta or plan.candidates_json (eliminates hardcoded drift)
            plan_meta: Dict[str, Any] = {}
            if getattr(plan, "candidates_json", None):
                try:
                    parsed_meta = json.loads(plan.candidates_json)
                    if isinstance(parsed_meta, dict):
                        plan_meta.update(parsed_meta)
                except Exception:
                    pass
            if target_meta:
                plan_meta.update(target_meta)

            from backend.app.core.risk_governor import resolve_trade_risk_pct
            risk_pct = resolve_trade_risk_pct(
                mode,
                st=st,
                pair_risk_pct=float(pair.risk_pct_scalp if mode == "SCALP" else pair.risk_pct_swing),
            )
            # [FIX] The M1-trigger route ignored the scorecard PAUSE and the adaptive risk multiplier that the
            # live-scan route applies, so a paused/poorly-performing cell could still trade at full risk via plans.
            if st is None or getattr(st, "adaptive_risk_enabled", True):
                try:
                    from backend.app.ai_brain.learning.scorecard_engine import get_cell_risk_multiplier
                    _cell = get_cell_risk_multiplier(
                        db,
                        symbol=symbol,
                        mode=mode,
                        session=infer_session_tag(now),
                        direction=direction,
                        strategy_id=None,
                    )
                    if _cell.get("paused"):
                        return {
                            "dispatched": False,
                            "status": "SCORECARD_PAUSED",
                            "reason": f"Scorecard cell paused for {symbol} {mode} {direction}.",
                        }
                    risk_pct = round(risk_pct * max(0.25, min(1.0, float(_cell.get("multiplier", 1.0)))), 4)
                except Exception as _ar_err:
                    logger.debug(f"Adaptive risk note on plan {symbol}: {_ar_err}")
            digits = int(pair.digits or 2)
            spread_price = spread_points * get_point_size(symbol, digits=digits)

            cand = TradeCandidate(
                symbol=symbol,
                mode=mode,
                direction=direction,
                entry=entry_price,
                sl=sl,
                tp1=tp1,
                tp2=tp2,
                spread_points=spread_points,
                spread_price=spread_price,
                m15_atr_14=m15_atr_14,
                htf_consensus=htf_bias_consensus,
                htf_bias=htf_bias_consensus,
                setup_archetype=plan.setup_archetype or "NONE",
                asset_class=getattr(pair, "asset_class", "FOREX"),
                digits=digits,
                max_spread_points=pair.max_spread_points,
                risk_pct=risk_pct,
                account_type=active_account,
                source="M1_TRIGGER_PLAN",
                ref_time_utc=now,
                context={
                    "adr_used_pct": float(plan_meta.get("adr_used_pct", 0.0) or 0.0),
                    "dealing_range_pct": float(plan_meta.get("dealing_range_pct", 50.0) or 50.0),
                    "h1_structure": plan_meta.get("h1_structure"),
                },
            )
            gate_res = gate_chain.evaluate(
                candidate=cand,
                capabilities=GateCapabilities.for_plan_dispatch(),
                db=db,
                pair=pair,
                settings_row=st,
                open_position_checker=self._check_symbol_open_position_lock,
                circuit_breaker_checker=self._check_daily_drawdown_circuit_breaker,
                cooldown_checker=self._check_post_exit_cooldown,
                portfolio_cap_checker=self._check_portfolio_and_correlation_caps,
            )
            if not gate_res.allowed:
                try:
                    from backend.app.ai_brain.learning.feature_store import record_trade_feature
                    from backend.app.ai_brain.learning.lifecycle_manager import evaluate_shadow_rules

                    shadow_hits = evaluate_shadow_rules(db, symbol, mode, gate_res.context or {})
                    record_trade_feature(
                        db=db,
                        symbol=symbol,
                        mode=mode,
                        direction=direction,
                        source="BLOCKED",
                        status="BLOCKED",
                        entry_price=entry_price,
                        sl=sl,
                        tp1=tp1,
                        tp2=tp2,
                        signal_source="M1_TRIGGER_PLAN",
                        blocked_by_gate=gate_res.gate_name,
                        blocked_by_rule_code=(gate_res.rule_hits[0]["rule_code"] if gate_res.rule_hits else None),
                        shadow_rule_hits=shadow_hits,
                        gate_result=gate_res.to_summary_dict(),
                        features={**(gate_res.context or {}), "m15_atr_14": m15_atr_14, "htf_consensus": htf_bias_consensus},
                        commit=True,
                    )
                except Exception as _tf_err:
                    logger.debug(f"Blocked plan feature logging note: {_tf_err}")
                return {
                    "dispatched": False,
                    "status": gate_res.status_code,
                    "reason": gate_res.primary_reason or f"Rejected by {gate_res.gate_name}",
                    "gate_result": gate_res.to_summary_dict(),
                }

            # Re-check Dealing Range hard guardrail at trigger time (no bypass for WAIT+radar plans)
            _dr_pct_trig = float(plan_meta.get("dealing_range_pct", 50.0) or 50.0)
            _arch_trig = str(plan.setup_archetype or "NONE").upper()
            if _arch_trig != "RANGE_EXTREME_FADE":
                if direction == "BUY" and _dr_pct_trig > 85.0:
                    return {
                        "dispatched": False,
                        "status": "BLOCKED_DEALING_RANGE",
                        "reason": f"Dealing range {_dr_pct_trig:.1f}% (>85% extreme premium) blocks BUY at trigger time.",
                    }
                if direction == "SELL" and _dr_pct_trig < 15.0:
                    return {
                        "dispatched": False,
                        "status": "BLOCKED_DEALING_RANGE",
                        "reason": f"Dealing range {_dr_pct_trig:.1f}% (<15% extreme discount) blocks SELL at trigger time.",
                    }

            # Phase 3.6: live_edge_gate check before LIVE AUTO dispatch
            if exec_mode == "AUTO" and active_account.upper() == "LIVE":
                from backend.app.ai_brain.learning.scorecard_engine import check_live_edge_gate
                edge_chk = check_live_edge_gate(db, account_type=active_account, execution_mode=exec_mode)
                if not edge_chk["allowed"]:
                    return {
                        "dispatched": False,
                        "status": "LIVE_EDGE_GATE_BLOCKED",
                        "reason": edge_chk["reason"],
                    }

            lots = gate_res.computed_lots

            rep = db.query(GeminiAnalysisReport).filter_by(id=plan.report_id).first() if plan.report_id else None
            if rep is None:
                rep = GeminiAnalysisReport(
                    account_type=active_account.upper(),
                    symbol=symbol,
                    market_regime="TRENDING_EXPANSION",
                    decision=f"EXECUTE_{mode}",
                    recommended_mode=mode,
                    confidence=plan.confidence or Decimal("0.80"),
                    entry_price=Decimal(str(entry_price)),
                    stop_loss=Decimal(str(sl)),
                    tp1=Decimal(str(tp1)),
                    tp2=Decimal(str(tp2)),
                    thesis_text=plan.thesis_text or f"M1 Trigger Watcher execution for TradePlan #{plan.id}",
                    execution_status="PLANNED",
                )
                db.add(rep)
                db.commit()
                db.refresh(rep)

            if exec_mode == "COPILOT":
                staged = await self._stage_copilot_setup(
                    report=rep,
                    symbol=symbol,
                    mode=mode,
                    magic=magic,
                    direction=direction,
                    lots=lots,
                    entry=entry_price,
                    sl=sl,
                    tp1=tp1,
                    tp2=tp2,
                    account_type=active_account,
                    db=db,
                    idempotency_key=idem_key,
                    signal_source="M1_TRIGGER_PLAN",
                    gate_result=gate_res.to_summary_dict(),
                )
                return {"dispatched": True, "status": "PLANNED", "trade_id": staged.id if staged else None, "idempotency_key": idem_key}

            await self._dispatch_auto_order(
                report=rep,
                symbol=symbol,
                mode=mode,
                magic=magic,
                direction=direction,
                lots=lots,
                entry=entry_price,
                sl=sl,
                tp1=tp1,
                tp2=tp2,
                account_type=active_account,
                db=db,
                is_limit_order=False,
                atr14_override=float(m15_atr_14 or 0.0),
                risk_pct_override=risk_pct,
                idempotency_key=idem_key,
                signal_source="M1_TRIGGER_PLAN",
                gate_result=gate_res.to_summary_dict(),
                require_auto_mode=True,
            )
            return {"dispatched": True, "status": rep.execution_status, "idempotency_key": idem_key}

    async def approve_copilot_setup(self, trade_id: int, db: Optional[Session] = None) -> Tuple[bool, str]:
        """User 1-click execution of a staged PLANNED setup (serialized per symbol to prevent races)."""
        # Resolve symbol first to acquire per-symbol lock before checking/dispatching
        sym_lookup_db = db or self._get_db()
        close_lookup = db is None
        try:
            row_sym = sym_lookup_db.query(TradeLedger.symbol).filter_by(id=trade_id).first()
            lock_sym = row_sym[0] if row_sym else f"TRADE_{trade_id}"
        finally:
            if close_lookup and sym_lookup_db:
                sym_lookup_db.close()

        async with self._get_symbol_lock(lock_sym):
            close_db = False
            local_db = db
            if local_db is None:
                local_db = self._get_db()
                close_db = True

            try:
                self.expire_stale_copilot_setups(local_db)
                trade = local_db.query(TradeLedger).filter_by(id=trade_id, status="PLANNED").first()
                if not trade:
                    existing_any = local_db.query(TradeLedger).filter_by(id=trade_id).first()
                    if existing_any and existing_any.status == "EXPIRED":
                        return False, f"Staged setup #{trade_id} has EXPIRED and cannot be executed."
                    return False, f"Staged setup #{trade_id} not found or already processed."

                st_cfg = local_db.query(AppSettings).filter_by(id=1).first()
                paper_enabled = bool(getattr(st_cfg, "paper_trading_enabled", False)) if st_cfg else False

                # [FIX] Approval previously only re-checked the 1-position lock. A staged setup could be
                # executed while the system was HALTED (kill switch) or after the daily breaker tripped.
                cur_mode = (st_cfg.execution_mode if st_cfg else "MONITOR") or "MONITOR"
                if cur_mode == "HALTED":
                    return False, "Copilot execution blocked: execution mode is HALTED."

                sym = trade.symbol
                # Check 1-position lock before approving copilot setup
                lock_ok, lock_msg = self._check_symbol_open_position_lock(sym, local_db)
                if not lock_ok:
                    return False, f"Copilot execution blocked: {lock_msg}"
                cb_ok, cb_msg = self._check_daily_drawdown_circuit_breaker(local_db)
                if not cb_ok:
                    return False, f"Copilot execution blocked: {cb_msg}"
                cd_ok, cd_msg = self._check_post_exit_cooldown(sym, trade.mode or "SCALP", local_db)
                if not cd_ok:
                    return False, f"Copilot execution blocked: {cd_msg}"
                rg_dec = risk_governor.evaluate_pre_trade(
                    local_db,
                    symbol=sym,
                    direction=trade.direction,
                    mode=trade.mode or "SCALP",
                    account_type=trade.account_type,
                    commit_state=False,
                )
                if not rg_dec.allowed:
                    return False, f"Copilot execution blocked by RiskGovernor ({rg_dec.code}): {rg_dec.reason}"

                lots = float(trade.lots)
                direction = trade.direction
                planned_entry = float(trade.entry_price)
                planned_sl = float(trade.sl)
                planned_tp2 = float(trade.tp2)
                tp1_snapshot = float(trade.tp1 or planned_entry)
                magic = trade.magic_number
                mode = trade.mode
                acc_type = trade.account_type
                trade_idem_key = trade.idempotency_key
            finally:
                if close_db and local_db:
                    local_db.close()
                    local_db = None

            wa_db = db or self._get_db()
            close_wa = db is None
            try:
                exec_res = await order_executor.execute_copilot_order(
                    symbol=sym,
                    mode=mode,
                    magic=magic,
                    direction=direction,
                    lots=lots,
                    planned_entry=planned_entry,
                    planned_sl=planned_sl,
                    planned_tp2=planned_tp2,
                    account_type=acc_type,
                    paper_trading_enabled=paper_enabled,
                    actor_runner=mt5_actor.run_position,
                    db=wa_db,
                    trade_id=trade_id,
                    idempotency_key=trade_idem_key,
                )
            finally:
                if close_wa and wa_db:
                    wa_db.close()
            if not exec_res.ok:
                return False, exec_res.message

            ticket = exec_res.ticket
            fill_price = exec_res.fill_price
            final_sl = exec_res.final_sl
            final_tp = exec_res.final_tp
            lots = exec_res.lots
            is_paper_copilot = exec_res.is_paper

            close_db = False
            local_db = db
            if local_db is None:
                local_db = self._get_db()
                close_db = True

            try:
                t = local_db.query(TradeLedger).filter_by(id=trade_id).first()
                if t:
                    t.position_id = ticket
                    t.order_ticket = ticket
                    t.status = "OPEN"
                    if is_paper_copilot:
                        t.account_type = "PAPER"
                    t.entry_price = Decimal(str(fill_price))
                    t.sl = Decimal(str(final_sl))
                    t.tp2 = Decimal(str(final_tp))
                    t.opened_at_utc = now_utc()
                    local_db.commit()
            finally:
                if close_db and local_db:
                    local_db.close()
                    local_db = None

        # Broadcast POSITION_OPENED to all UI clients via WebSocket
        try:
            await manager.broadcast({
                "type": "POSITION_OPENED",
                "account_type": "PAPER" if is_paper_copilot else acc_type,
                "trade_id": trade_id,
                "symbol": sym,
                "ticket": ticket,
                "direction": direction,
                "lots": lots,
                "entry_price": fill_price,
                "sl": final_sl,
                "tp2": final_tp,
            })
        except Exception as e:
            logger.warning(f"Could not broadcast POSITION_OPENED: {e}")

        # Send Telegram Execution Alert for Copilot Trade (skip for PAPER trades)
        if not is_paper_copilot:
            try:
                from backend.app.ai_brain.telegram_notifier import telegram_notifier
                tp1_val = tp1_snapshot
                cash_r = float(lots * abs(fill_price - final_sl) * 100.0) if final_sl else 50.0
                asyncio.create_task(
                    telegram_notifier.notify_trade_executed(
                        ticket=ticket,
                        symbol=sym,
                        mode=mode or "SWING",
                        direction=direction,
                        lots=lots,
                        entry_price=fill_price,
                        sl=final_sl,
                        tp1=tp1_val,
                        tp2=final_tp,
                        cash_risk=cash_r,
                        risk_pct=0.50,
                        spread_points=12,
                        confidence=0.90,
                        ai_summary="Copilot manual execution confirmed by operator.",
                    )
                )
            except Exception as te:
                logger.debug(f"Copilot Telegram alert note: {te}")

        return True, f"Successfully executed Copilot trade #{ticket} on {sym} ({lots} lots at {fill_price})."

    async def reject_copilot_setup(self, trade_id: int, db: Optional[Session] = None) -> Tuple[bool, str]:
        """User dismissal of a staged PLANNED setup."""
        close_db = False
        if db is None:
            db = self._get_db()
            close_db = True

        try:
            trade = db.query(TradeLedger).filter_by(id=trade_id, status="PLANNED").first()
            if not trade:
                return False, f"Staged setup #{trade_id} not found."
            trade.status = "REJECTED"
            db.commit()
        finally:
            if close_db and db:
                db.close()
                db = None

        return True, f"Dismissed Copilot setup #{trade_id}."

    def update_intervals(
        self,
        global_interval_sec: Optional[int] = None,
        pair_intervals: Optional[Dict[str, int]] = None,
    ) -> None:
        """Update scan intervals in MySQL and reset in-memory countdown timers."""
        with self._get_db() as db:
            if global_interval_sec and global_interval_sec > 0:
                st = db.query(AppSettings).filter_by(id=1).first()
                if st:
                    st.global_scan_interval_sec = global_interval_sec

            if pair_intervals:
                for sym, val in pair_intervals.items():
                    p = db.query(TradingPairBot).filter(
                        (TradingPairBot.symbol == sym) | (TradingPairBot.symbol == f"{sym}#")
                    ).first()
                    if p:
                        p.scan_interval_sec = val

            db.commit()
            self._sync_pair_schedules(db)

        # Reset next scan time immediately
        now = now_utc()
        for sym, sched in self.pair_schedules.items():
            sched["next_scan_utc"] = now


scheduler = LiveIntervalScheduler()
