"""Single Source of Truth (SSOT) MT5 Order Execution Gateway (V4 Phase 1.3).

Centralizes all broker order-send logic previously duplicated across:
  - `scheduler._dispatch_auto_order`
  - `scheduler.approve_copilot_setup`
  - `api/routes/trades.py::execute_manual_order`
  - `position_manager.py` (filling-mode selection)

Enforces:
  - Symbol-suffix resolution & MarketWatch selection
  - Single filling-mode selection (`IOC` -> `FOK` -> `RETURN`)
  - `max_tp_price_distance` clamping from `core/instruments.py`
  - Anti-chase drift guard using real M15 ATR (`atr14_override` or packet ATR, fallback from `instruments.py`)
  - Live-equity sizing via `AccountStateService` + `risk_engine.calculate_lot_size` (zero invented balances!)
  - Broker-side expiry (`ORDER_TIME_SPECIFIED`) on all resting limit orders (`_LIMIT_TTL_MIN_SCALP` / `_LIMIT_TTL_MIN_SWING`)
  - Unified retcode handling (`10008` PLACED, `10009` DONE)
  - Strict MT5 offline isolation (`MT5_OFFLINE` abort unless `paper_trading_enabled` is explicitly ON)
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import logging
import re
from typing import Any, Callable, Dict, Optional, Tuple
import uuid

from sqlalchemy.orm import Session

from backend.app.core.account_state import account_state_service
from backend.app.core.clock_sync import now_utc
from backend.app.core.instruments import (
    get_atr_fallback,
    get_default_deviation,
    get_symbol_spec,
    resolve_mt5_symbol,
)
from backend.app.core.risk_engine import risk_engine
from backend.app.core.risk_governor import clamp_adaptive_risk_multiplier, resolve_trade_risk_pct
from backend.app.db.models import AppSettings, TradeLedger, TradingPairBot
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.mt5_bridge.mt5_actor import PriorityLevel, mt5_actor

logger = logging.getLogger(__name__)

_LIMIT_TTL_MIN_SCALP = 20
_LIMIT_TTL_MIN_SWING = 90
_COMMENT_HASH_RE = re.compile(r"AB_[0-9a-f]{12}")


def make_order_comment_hash(idempotency_key: str) -> str:
    """Deterministic 15-char tag (`AB_<12-hex>`) derived from idempotency_key for MT5 order comments."""
    digest = hashlib.sha256((idempotency_key or "").encode("utf-8")).hexdigest()[:12]
    return f"AB_{digest}"


def extract_order_comment_hash(comment: Optional[str]) -> Optional[str]:
    """Extract the `AB_<12-hex>` write-ahead correlation tag from an MT5 order/position/deal comment."""
    if not comment:
        return None
    m = _COMMENT_HASH_RE.search(str(comment))
    return m.group(0) if m else None


def _read_fresh_execution_mode(db: Optional[Session]) -> Optional[str]:
    """Re-read AppSettings.execution_mode directly from DB (bypassing ORM identity cache)."""
    if db is None:
        return None
    try:
        st = db.query(AppSettings).filter_by(id=1).populate_existing().first()
        return (st.execution_mode or "").upper() if st else None
    except Exception:
        return None


def select_filling_mode(mt5_mod: Any, info: Any) -> int:
    """Single source of truth for MT5 symbol filling mode selection (IOC -> FOK -> RETURN)."""
    filling = mt5_mod.ORDER_FILLING_IOC
    if info is not None and hasattr(info, "filling_mode"):
        fm = info.filling_mode
        if fm & 2:
            filling = mt5_mod.ORDER_FILLING_IOC
        elif fm & 1:
            filling = mt5_mod.ORDER_FILLING_FOK
        else:
            filling = mt5_mod.ORDER_FILLING_RETURN
    return filling


def resolve_mt5_symbol_info(mt5_mod: Any, symbol: str) -> Tuple[Optional[str], Any, Any]:
    """Resolve broker symbol suffix, select in MarketWatch, and return (actual_sym, info, tick)."""
    clean_sym = symbol.rstrip("#")
    candidates = [symbol, clean_sym, f"{clean_sym}#"]
    for s in candidates:
        inf = mt5_mod.symbol_info(s)
        if inf is not None:
            mt5_mod.symbol_select(s, True)
            tick = mt5_mod.symbol_info_tick(s)
            return s, inf, tick
    return None, None, None


def clamp_tp_price(symbol: str, direction: str, ref_price: float, tp: float, digits: int) -> float:
    """Clamp TP within symbol's `max_tp_price_distance` ceiling when configured."""
    if tp <= 0:
        return tp
    spec = get_symbol_spec(symbol)
    max_tp_dist = float(getattr(spec, "max_tp_price_distance", 0.0) or 0.0) if spec else 0.0
    if max_tp_dist > 0 and abs(tp - ref_price) > max_tp_dist:
        clamped = round(
            (ref_price + max_tp_dist) if direction.upper() == "BUY" else (ref_price - max_tp_dist),
            digits,
        )
        logger.info(
            f"[{symbol}] Pre-order TP clamped by max_tp_price_distance={max_tp_dist}: {tp} -> {clamped}"
        )
        return clamped
    return tp


@dataclass
class ExecutionResult:
    ok: bool
    status: str  # "EXECUTED", "PENDING_LIMIT", "PAPER_EXECUTED", "MT5_OFFLINE", "REJECTED"
    ticket: int = 0
    deal: int = 0
    symbol: str = ""
    fill_price: float = 0.0
    lots: float = 0.0
    final_sl: float = 0.0
    final_tp: float = 0.0
    is_limit_order: bool = False
    is_paper: bool = False
    account_type: str = "DEMO"
    equity_used: float = 0.0
    risk_pct_used: float = 0.50
    message: str = ""
    raw_request: Optional[Dict[str, Any]] = None
    ledger_id: Optional[int] = None
    idempotency_key: Optional[str] = None
    order_comment_hash: Optional[str] = None


class OrderExecutor:
    """Unified order dispatcher for AUTO, COPILOT, and MANUAL executions."""

    @staticmethod
    def _write_ahead_submitting_row(
        db: Optional[Session],
        *,
        account_type: str,
        symbol: str,
        magic: int,
        mode: str,
        direction: str,
        lots: float,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float,
        is_limit_order: bool,
        idempotency_key: str,
        comment_hash: str,
        signal_source: Optional[str] = None,
    ) -> Optional[int]:
        """Insert a write-ahead `SUBMITTING` TradeLedger intent row before calling mt5.order_send."""
        if db is None:
            return None
        existing = db.query(TradeLedger).filter_by(idempotency_key=idempotency_key).first()
        if existing is not None:
            return existing.id
        safe_lots = Decimal(str(round(max(0.01, float(lots or 0.01)), 4)))
        row = TradeLedger(
            account_type=account_type.upper(),
            position_id=0,
            order_ticket=0,
            symbol=symbol,
            magic_number=int(magic),
            mode=mode.upper(),
            direction=direction.upper(),
            status="SUBMITTING",
            entry_order_type="LIMIT" if is_limit_order else "MARKET",
            idempotency_key=idempotency_key,
            order_comment_hash=comment_hash,
            signal_source=signal_source,
            lots=safe_lots,
            initial_lots=safe_lots,
            entry_price=Decimal(str(round(float(entry or 0.0), 6))),
            sl=Decimal(str(round(float(sl or 0.0), 6))),
            initial_sl=Decimal(str(round(float(sl or 0.0), 6))),
            tp1=Decimal(str(round(float(tp1 or tp2 or 0.0), 6))),
            tp2=Decimal(str(round(float(tp2 or 0.0), 6))),
            opened_at_utc=now_utc(),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id

    async def execute_auto_order(
        self,
        *,
        symbol: str,
        mode: str,
        magic: int,
        direction: str,
        lots: float,
        entry: float,
        sl: float,
        tp2: float,
        account_type: str,
        db: Optional[Session] = None,
        is_limit_order: bool = False,
        atr14: float = 0.0,
        risk_multiplier: float = 1.0,
        actor_runner: Any = None,
        risk_pct_override: Optional[float] = None,
        idempotency_key: Optional[str] = None,
        tp1: float = 0.0,
        write_ahead: bool = True,
        require_auto_mode: bool = False,
        signal_source: Optional[str] = None,
        post_send_hook: Optional[Callable[[], None]] = None,
        cap_tp_distance: bool = True,
    ) -> ExecutionResult:
        """Execute an autonomous MARKET or Anti-Chase LIMIT order (or PAPER / MT5_OFFLINE).

        V5 Phase 1 guarantees:
          - Re-reads execution_mode immediately before order_send (Rule 6: never send when HALTED).
          - Writes a `SUBMITTING` TradeLedger intent row with unique idempotency_key + short hash
            in MT5 order comment BEFORE calling order_send (Rule 4).
          - Clamps adaptive risk_multiplier strictly to [0.0, 1.0] (Rule 3: reduce-only).
        """
        mode_u = (mode or "SCALP").upper()
        dir_u = (direction or "BUY").upper()
        run_position = actor_runner or mt5_actor.run_position

        # Rule 6: Re-read execution_mode fresh before touching broker
        fresh_mode = _read_fresh_execution_mode(db)
        if fresh_mode == "HALTED":
            return ExecutionResult(
                ok=False,
                status="MODE_HALTED",
                symbol=symbol,
                message="Order aborted: execution_mode is HALTED.",
            )
        if require_auto_mode and fresh_mode is not None and fresh_mode != "AUTO":
            return ExecutionResult(
                ok=False,
                status="MODE_CHANGED",
                symbol=symbol,
                message=f"AUTO order aborted: execution_mode changed to {fresh_mode} before order_send.",
            )

        # Phase 7 Hardening: Hard entry lock when ledger/broker divergence lasts > 2 reconcile passes
        from backend.app.core.hardening import divergence_lock

        div_blocked, div_reason = divergence_lock.is_blocked(account_type)
        if div_blocked:
            return ExecutionResult(
                ok=False,
                status="DIVERGENCE_BLOCKED",
                symbol=symbol,
                account_type=account_type.upper(),
                message=div_reason,
            )

        # Read settings & risk parameters once (SSOT: AppSettings style ceiling + pair, hard-capped)
        risk_pct = 0.50
        paper_trading_enabled = False
        max_dollar_risk = 50.0
        micro_eq_thresh = 250.0
        micro_max_pct = 5.0
        st_cfg = None
        pair_risk = None
        if db is not None:
            st_cfg = db.query(AppSettings).filter_by(id=1).populate_existing().first()
            if st_cfg:
                paper_trading_enabled = bool(getattr(st_cfg, "paper_trading_enabled", False))
                max_dollar_risk = float(getattr(st_cfg, "max_dollar_risk_per_trade", 50.0) or 50.0)
                micro_eq_thresh = float(getattr(st_cfg, "micro_account_equity_threshold", 250.0) or 250.0)
                micro_max_pct = float(getattr(st_cfg, "micro_account_max_risk_pct", 5.0) or 5.0)
            p_bot = db.query(TradingPairBot).filter(
                (TradingPairBot.symbol == symbol) | (TradingPairBot.symbol == f"{symbol}#")
            ).first()
            if p_bot:
                pair_risk = float(p_bot.risk_pct_scalp if mode_u == "SCALP" else p_bot.risk_pct_swing)
        risk_pct = resolve_trade_risk_pct(
            mode_u,
            st=st_cfg,
            pair_risk_pct=pair_risk,
            risk_pct_override=risk_pct_override,
        )

        # Rule 3: Bounded adaptive risk multiplier strictly in [0.0, 1.0] (reduce-only)
        clamped_mult = clamp_adaptive_risk_multiplier(risk_multiplier)
        if clamped_mult <= 0.0:
            return ExecutionResult(
                ok=False,
                status="REJECTED",
                symbol=symbol,
                account_type=account_type.upper(),
                risk_pct_used=0.0,
                message="Order rejected: adaptive risk multiplier is 0.0 (paused).",
            )
        eff_risk_pct = risk_pct * clamped_mult
        eff_max_dollar = min(max_dollar_risk, max_dollar_risk * clamped_mult)

        snap_pre = account_state_service.get_account_state(db=db, account_type=account_type)
        profile_equity = snap_pre.equity

        eff_atr = float(atr14 or 0.0)
        if eff_atr <= 0:
            eff_atr = get_atr_fallback(symbol)

        if not mt5_connector.is_connected:
            if not paper_trading_enabled:
                return ExecutionResult(
                    ok=False,
                    status="MT5_OFFLINE",
                    symbol=symbol,
                    account_type=account_type.upper(),
                    equity_used=profile_equity,
                    risk_pct_used=eff_risk_pct,
                    message=f"MT5_OFFLINE: Aborting AUTO order for {symbol}; no OPEN TradeLedger row created.",
                )
            paper_ticket = int(datetime.now(timezone.utc).timestamp() * 1000) % 100000000
            return ExecutionResult(
                ok=True,
                status="PAPER_EXECUTED",
                ticket=paper_ticket,
                symbol=symbol,
                fill_price=float(entry),
                lots=float(lots),
                final_sl=float(sl),
                final_tp=float(tp2),
                is_limit_order=bool(is_limit_order),
                is_paper=True,
                account_type="PAPER",
                equity_used=profile_equity,
                risk_pct_used=eff_risk_pct,
                message="Paper execution recorded (MT5 offline).",
            )

        import MetaTrader5 as mt5

        # Rule 4: Write-ahead SUBMITTING row + deterministic short comment hash BEFORE order_send
        eff_idem_key = idempotency_key or f"AUTO:{account_type.upper()}:{symbol}:{mode_u}:{uuid.uuid4().hex[:16]}"
        comment_hash = make_order_comment_hash(eff_idem_key)
        wa_ledger_id: Optional[int] = None
        if write_ahead and db is not None:
            wa_ledger_id = self._write_ahead_submitting_row(
                db,
                account_type=account_type,
                symbol=symbol,
                magic=magic,
                mode=mode_u,
                direction=dir_u,
                lots=lots,
                entry=entry,
                sl=sl,
                tp1=tp1,
                tp2=tp2,
                is_limit_order=is_limit_order,
                idempotency_key=eff_idem_key,
                comment_hash=comment_hash,
                signal_source=signal_source,
            )

        # Rule 6: Re-read execution_mode one last time immediately before submitting to MT5 actor
        fresh_mode_2 = _read_fresh_execution_mode(db)
        if fresh_mode_2 == "HALTED" or (require_auto_mode and fresh_mode_2 is not None and fresh_mode_2 != "AUTO"):
            if wa_ledger_id is not None and db is not None:
                wa_row = db.query(TradeLedger).filter_by(id=wa_ledger_id).first()
                if wa_row and wa_row.status == "SUBMITTING":
                    wa_row.status = "CANCELLED"
                    wa_row.exit_reason = f"MODE_ABORT_{fresh_mode_2}"
                    db.commit()
            return ExecutionResult(
                ok=False,
                status="MODE_HALTED" if fresh_mode_2 == "HALTED" else "MODE_CHANGED",
                symbol=symbol,
                ledger_id=wa_ledger_id,
                idempotency_key=eff_idem_key,
                order_comment_hash=comment_hash,
                message=f"Order aborted immediately before order_send: execution_mode is {fresh_mode_2}.",
            )

        deviation = get_default_deviation(symbol)

        def _send_order():
            local_is_limit = bool(is_limit_order)
            actual_sym, info, tick = resolve_mt5_symbol_info(mt5, symbol)
            if not actual_sym or not tick or (tick.ask <= 0 and tick.bid <= 0):
                return None, f"Could not obtain live quotes for '{symbol}' from MT5 broker."

            digits = getattr(info, "digits", 2)
            live_price = tick.ask if dir_u == "BUY" else tick.bid

            # Smart Anti-Chase Drift Guard (real M15 ATR)
            drift = abs(live_price - entry)
            max_drift = 0.15 * eff_atr
            if drift > max_drift:
                local_is_limit = True
                logger.info(
                    f"Smart Anti-Chase Guard: Price drifted {drift:.4f} > {max_drift:.4f} (0.15*ATR) on {symbol}. "
                    f"Converting from MARKET to resting LIMIT order at {entry}."
                )

            filling = select_filling_mode(mt5, info)

            # If limit price has already been crossed favorably, execute MARKET
            if local_is_limit:
                if dir_u == "BUY" and entry >= tick.ask:
                    local_is_limit = False
                elif dir_u == "SELL" and entry <= tick.bid:
                    local_is_limit = False

            cur_sl = float(sl)
            ref_p = entry if local_is_limit else live_price
            # Swing-ladder orders keep their real last target: earlier targets bank profit on the way there
            cur_tp = clamp_tp_price(symbol, dir_u, ref_p, float(tp2), digits) if cap_tp_distance else round(float(tp2), digits)

            if dir_u == "BUY":
                ref_bid = entry if local_is_limit else tick.bid
                ref_ask = entry if local_is_limit else tick.ask
                if cur_sl >= ref_bid or (cur_tp > 0 and cur_tp <= ref_ask):
                    return None, f"Order rejected: BUY prices invalid against ref quote (RefBid {ref_bid}, RefAsk {ref_ask}, SL {cur_sl}, TP {cur_tp})"
            else:
                ref_ask = entry if local_is_limit else tick.ask
                ref_bid = entry if local_is_limit else tick.bid
                if cur_sl <= ref_ask or (cur_tp > 0 and cur_tp >= ref_bid):
                    return None, f"Order rejected: SELL prices invalid against ref quote (RefBid {ref_bid}, RefAsk {ref_ask}, SL {cur_sl}, TP {cur_tp})"

            # Live-equity lot sizing via RiskEngine (INVARIANT #5: never invent a balance)
            contract_size = float(getattr(info, "trade_contract_size", 100.0) or 100.0)
            tick_size = float(getattr(info, "trade_tick_size", 0.01) or 0.01)
            tick_val = float(getattr(info, "trade_tick_value", 1.0) or 1.0)
            vol_min = float(getattr(info, "volume_min", 0.01) or 0.01)
            vol_max = float(getattr(info, "volume_max", 100.0) or 100.0)
            vol_step = float(getattr(info, "volume_step", 0.01) or 0.01)

            live_equity = 0.0
            try:
                _acc = mt5.account_info()
                if _acc is not None and float(getattr(_acc, "equity", 0.0) or 0.0) > 0:
                    live_equity = float(_acc.equity)
            except Exception:
                live_equity = 0.0
            sizing_equity = live_equity if live_equity > 0 else float(profile_equity)
            if sizing_equity <= 0:
                return None, "Order aborted: account equity unknown (no live MT5 equity and no synced profile equity)."

            ok_lot, vol, lot_msg = risk_engine.calculate_lot_size(
                equity=float(sizing_equity),
                risk_pct=float(eff_risk_pct),
                entry_price=float(entry if local_is_limit else live_price),
                sl_price=float(cur_sl),
                contract_size=contract_size,
                tick_size=tick_size,
                tick_value=tick_val,
                volume_min=vol_min,
                volume_max=vol_max,
                volume_step=vol_step,
                max_dollar_risk=eff_max_dollar,
                micro_account_equity_threshold=micro_eq_thresh,
                micro_account_max_risk_pct=micro_max_pct,
            )
            if not ok_lot:
                return None, f"RiskEngine rejected lot size: {lot_msg}"

            # Hard pre-order_send safety cap: dollar risk at SL MUST NEVER exceed 2.0% of equity
            _sl_dist_cap = abs(float(entry if local_is_limit else live_price) - float(cur_sl))
            _val_per_lot_cap = (
                (_sl_dist_cap / tick_size) * tick_val
                if (tick_size > 0 and tick_val > 0)
                else (_sl_dist_cap * contract_size)
            )
            _hard_max_usd = float(sizing_equity) * 0.02
            if _val_per_lot_cap > 0 and (vol * _val_per_lot_cap) > (_hard_max_usd + 1e-6):
                import math as _math
                _capped_vol = _math.floor((_hard_max_usd / _val_per_lot_cap) / vol_step) * vol_step
                _capped_vol = round(max(0.0, _capped_vol), 4)
                if _capped_vol < vol_min:
                    return (
                        None,
                        f"Hard 2% equity risk cap breached: min lot {vol_min} risks "
                        f"${vol_min * _val_per_lot_cap:.2f} > 2% of ${sizing_equity:.2f} (${_hard_max_usd:.2f}).",
                    )
                logger.warning(
                    f"[HARD_2PCT_CAP] {symbol}: clamped lots {vol}->{_capped_vol} "
                    f"(${_capped_vol * _val_per_lot_cap:.2f} <= ${_hard_max_usd:.2f})"
                )
                vol = _capped_vol

            embed_hash = idempotency_key is not None
            if local_is_limit:
                order_type = mt5.ORDER_TYPE_BUY_LIMIT if dir_u == "BUY" else mt5.ORDER_TYPE_SELL_LIMIT
                ttl_min = _LIMIT_TTL_MIN_SCALP if mode_u == "SCALP" else _LIMIT_TTL_MIN_SWING
                req = {
                    "action": mt5.TRADE_ACTION_PENDING,
                    "symbol": actual_sym,
                    "volume": float(vol),
                    "type": order_type,
                    "price": round(entry, digits),
                    "sl": round(cur_sl, digits),
                    "tp": round(cur_tp, digits),
                    "type_filling": filling,
                    "type_time": mt5.ORDER_TIME_SPECIFIED,
                    "expiration": int(tick.time) + ttl_min * 60,
                    "magic": magic,
                    "comment": f"AL_{mode_u[:3]}|{comment_hash}" if embed_hash else f"AUTO_LIMIT_{mode_u}",
                }
            else:
                order_type = mt5.ORDER_TYPE_BUY if dir_u == "BUY" else mt5.ORDER_TYPE_SELL
                req = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "symbol": actual_sym,
                    "volume": float(vol),
                    "type": order_type,
                    "price": round(live_price, digits),
                    "sl": round(cur_sl, digits),
                    "tp": round(cur_tp, digits),
                    "deviation": deviation,
                    "type_filling": filling,
                    "magic": magic,
                    "comment": f"AU_{mode_u[:3]}|{comment_hash}" if embed_hash else f"AUTO_{mode_u}",
                }

            try:
                res = mt5.order_send(req)
                return res, cur_sl, cur_tp, float(vol), local_is_limit, sizing_equity, req
            except Exception as ex:
                return None, f"MT5 order_send exception: {str(ex)}"

        try:
            outcome = await run_position(_send_order)
        except Exception as e:
            logger.error(f"AUTO Order actor exception: {e}", exc_info=True)
            return ExecutionResult(ok=False, status="REJECTED", symbol=symbol, message=str(e))

        def _mark_wa_failed(reason_tag: str) -> None:
            if wa_ledger_id is not None and db is not None:
                try:
                    wa_row = db.query(TradeLedger).filter_by(id=wa_ledger_id).first()
                    if wa_row and wa_row.status == "SUBMITTING":
                        wa_row.status = "FAILED"
                        wa_row.exit_reason = reason_tag[:32]
                        db.commit()
                except Exception as _we:
                    logger.error(f"Could not mark write-ahead row #{wa_ledger_id} FAILED: {_we}")

        if isinstance(outcome, tuple) and len(outcome) == 7:
            res, final_sl, final_tp, filled_vol, final_is_limit, sizing_eq, raw_req = outcome
            # [FIX] 10010 = TRADE_RETCODE_DONE_PARTIAL: a position WAS opened (partially). Treating it as a
            # failure left a live position with no TradeLedger row (no BE/partials/reconcile). Record it.
            if res and res.retcode in (10008, 10009, 10010):
                # Some brokers return price=0 on market DONE; fall back to the requested price, never 0.
                fill_p = float(entry if final_is_limit else (getattr(res, "price", 0.0) or raw_req.get("price") or entry))
                final_lots = float(getattr(res, "volume", 0.0) or filled_vol or lots)
                broker_ticket = int(res.order)
                if post_send_hook is not None:
                    post_send_hook()
                if wa_ledger_id is not None and db is not None:
                    try:
                        wa_row = db.query(TradeLedger).filter_by(id=wa_ledger_id).first()
                        if wa_row is not None:
                            wa_row.position_id = broker_ticket
                            wa_row.order_ticket = broker_ticket
                            wa_row.status = "PENDING" if final_is_limit else "OPEN"
                            wa_row.entry_order_type = "LIMIT" if final_is_limit else "MARKET"
                            wa_row.lots = Decimal(str(round(final_lots, 4)))
                            wa_row.initial_lots = Decimal(str(round(final_lots, 4)))
                            wa_row.entry_price = Decimal(str(round(fill_p, 6)))
                            wa_row.sl = Decimal(str(round(float(final_sl), 6)))
                            wa_row.initial_sl = Decimal(str(round(float(final_sl), 6)))
                            wa_row.tp2 = Decimal(str(round(float(final_tp), 6)))
                            db.commit()
                    except Exception as db_exc:
                        # Rule 4: The SUBMITTING row stays in DB with order_comment_hash so restart reconciler recovers it!
                        logger.error(
                            f"Post-send DB update failed for write-ahead row #{wa_ledger_id} "
                            f"(ticket #{broker_ticket}, hash {comment_hash}): {db_exc}"
                        )
                        try:
                            db.rollback()
                        except Exception:
                            pass
                return ExecutionResult(
                    ok=True,
                    status="PENDING_LIMIT" if final_is_limit else "EXECUTED",
                    ticket=broker_ticket,
                    deal=int(getattr(res, "deal", 0) or 0),
                    symbol=symbol,
                    fill_price=fill_p,
                    lots=final_lots,
                    final_sl=float(final_sl),
                    final_tp=float(final_tp),
                    is_limit_order=bool(final_is_limit),
                    is_paper=False,
                    account_type=account_type.upper(),
                    equity_used=float(sizing_eq),
                    risk_pct_used=eff_risk_pct,
                    message="OK",
                    raw_request=raw_req,
                    ledger_id=wa_ledger_id,
                    idempotency_key=eff_idem_key,
                    order_comment_hash=comment_hash,
                )
            err_msg = res.comment if res else "Order send failed"
            code = getattr(res, "retcode", "N/A")
            _mark_wa_failed(f"BROKER_REJECT_{code}")
            return ExecutionResult(
                ok=False,
                status="REJECTED",
                symbol=symbol,
                ledger_id=wa_ledger_id,
                idempotency_key=eff_idem_key,
                order_comment_hash=comment_hash,
                message=f"AUTO Order failed on broker: {err_msg} (retcode: {code})",
            )

        err_detail = outcome[1] if (isinstance(outcome, tuple) and len(outcome) >= 2) else str(outcome)
        _mark_wa_failed("ORDER_PRECHECK_FAILED")
        return ExecutionResult(
            ok=False,
            status="REJECTED",
            symbol=symbol,
            ledger_id=wa_ledger_id,
            idempotency_key=eff_idem_key,
            order_comment_hash=comment_hash,
            message=str(err_detail),
        )

    async def execute_copilot_order(
        self,
        *,
        symbol: str,
        mode: str,
        magic: int,
        direction: str,
        lots: float,
        planned_entry: float,
        planned_sl: float,
        planned_tp2: float,
        account_type: str,
        paper_trading_enabled: bool = False,
        actor_runner: Any = None,
        db: Optional[Session] = None,
        trade_id: Optional[int] = None,
        idempotency_key: Optional[str] = None,
    ) -> ExecutionResult:
        """Execute a user-approved Copilot staged order (or PAPER / MT5_OFFLINE)."""
        mode_u = (mode or "SWING").upper()
        dir_u = (direction or "BUY").upper()
        run_position = actor_runner or mt5_actor.run_position

        # Rule 6: Re-read execution_mode immediately before order_send
        fresh_mode = _read_fresh_execution_mode(db)
        if fresh_mode == "HALTED":
            return ExecutionResult(
                ok=False,
                status="MODE_HALTED",
                symbol=symbol,
                message="Copilot order aborted: execution_mode is HALTED.",
            )

        if not mt5_connector.is_connected:
            if not paper_trading_enabled:
                return ExecutionResult(
                    ok=False,
                    status="MT5_OFFLINE",
                    symbol=symbol,
                    message="MT5_OFFLINE: Cannot execute staged Copilot setup while MT5 terminal is disconnected.",
                )
            paper_ticket = int(datetime.now(timezone.utc).timestamp() * 1000) % 100000000
            return ExecutionResult(
                ok=True,
                status="PAPER_EXECUTED",
                ticket=paper_ticket,
                symbol=symbol,
                fill_price=float(planned_entry),
                lots=float(lots),
                final_sl=float(planned_sl),
                final_tp=float(planned_tp2),
                is_limit_order=False,
                is_paper=True,
                account_type="PAPER",
                message="Paper Copilot execution recorded (MT5 offline).",
            )

        import MetaTrader5 as mt5

        eff_idem_key = idempotency_key or f"COPILOT:{trade_id or uuid.uuid4().hex[:16]}"
        comment_hash = make_order_comment_hash(eff_idem_key)
        if db is not None and trade_id is not None:
            tr_row = db.query(TradeLedger).filter_by(id=trade_id).first()
            if tr_row and tr_row.status == "PLANNED":
                tr_row.status = "SUBMITTING"
                tr_row.order_comment_hash = comment_hash
                if not tr_row.idempotency_key:
                    tr_row.idempotency_key = eff_idem_key
                db.commit()

        deviation = get_default_deviation(symbol)

        def _send():
            actual_sym, info, tick = resolve_mt5_symbol_info(mt5, symbol)
            if not actual_sym or not tick or (tick.ask <= 0 and tick.bid <= 0):
                return None, f"Could not obtain live quotes for '{symbol}' from MT5 broker."

            live_p = tick.ask if dir_u == "BUY" else tick.bid
            order_type = mt5.ORDER_TYPE_BUY if dir_u == "BUY" else mt5.ORDER_TYPE_SELL
            filling = select_filling_mode(mt5, info)
            digits = getattr(info, "digits", 2)

            cur_sl = float(planned_sl)
            cur_tp = float(planned_tp2)

            # An approved setup whose stop/target is already on the wrong side of the live quote is INVALIDATED
            # (price has run through the stop or the target). Never re-anchor it around the current price.
            if dir_u == "BUY":
                is_valid = (cur_sl < tick.bid) and (cur_tp == 0 or cur_tp > tick.ask)
            else:
                is_valid = (cur_sl > tick.ask) and (cur_tp == 0 or cur_tp < tick.bid)
            if not is_valid:
                return None, (
                    f"Staged setup invalidated: planned SL {cur_sl} / TP {cur_tp} no longer valid vs live "
                    f"Bid {tick.bid} / Ask {tick.ask}. Re-plan instead of approving a stale setup."
                )

            cur_tp = clamp_tp_price(symbol, dir_u, live_p, cur_tp, digits)

            vol = float(lots)
            if hasattr(info, "volume_min") and vol < info.volume_min:
                vol = info.volume_min
            if hasattr(info, "volume_step") and info.volume_step > 0:
                vol = round(vol / info.volume_step) * info.volume_step

            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": actual_sym,
                "volume": float(vol),
                "type": order_type,
                "price": round(live_p, digits),
                "sl": round(cur_sl, digits),
                "tp": round(cur_tp, digits),
                "deviation": deviation,
                "type_filling": filling,
                "magic": magic,
                "comment": f"CP_{mode_u[:3]}|{comment_hash}",
            }
            try:
                res = mt5.order_send(req)
                return res, cur_sl, cur_tp, float(vol), req
            except Exception as ex:
                return None, f"MT5 order_send exception: {str(ex)}"

        try:
            outcome = await run_position(_send)
        except Exception as e:
            logger.error(f"Error in mt5_actor executing Copilot trade: {e}", exc_info=True)
            return ExecutionResult(ok=False, status="REJECTED", symbol=symbol, message=f"MT5 execution exception: {str(e)}")

        if isinstance(outcome, tuple) and len(outcome) == 5:
            res, final_sl, final_tp, filled_vol, raw_req = outcome
            if res and res.retcode in (10008, 10009, 10010):  # [FIX] partial fill also opens a position
                return ExecutionResult(
                    ok=True,
                    status="EXECUTED",
                    ticket=int(res.order),
                    symbol=symbol,
                    fill_price=float(getattr(res, "price", 0.0) or raw_req.get("price") or 0.0),
                    lots=float(getattr(res, "volume", 0.0) or filled_vol or lots),
                    final_sl=float(final_sl),
                    final_tp=float(final_tp),
                    is_paper=False,
                    account_type=account_type.upper(),
                    message="OK",
                    raw_request=raw_req,
                )
            comment = res.comment if res else "Unknown broker error"
            code = res.retcode if res else "N/A"
            return ExecutionResult(
                ok=False,
                status="REJECTED",
                symbol=symbol,
                message=f"Broker rejected order: {comment} (retcode: {code})",
            )
        if isinstance(outcome, tuple) and len(outcome) == 2:
            return ExecutionResult(ok=False, status="REJECTED", symbol=symbol, message=f"Broker rejected order: {outcome[1]}")
        return ExecutionResult(ok=False, status="REJECTED", symbol=symbol, message="Failed to execute order on MT5 broker.")

    async def execute_manual_order(
        self,
        *,
        symbol: str,
        order_type: str,
        lots: float,
        sl: float,
        tp: Optional[float] = None,
        comment: str = "Manual Portal Execution",
        db: Optional[Session] = None,
        account_type: str = "DEMO",
        idempotency_key: Optional[str] = None,
    ) -> ExecutionResult:
        """Execute a manual BUY/SELL order with mandatory hard SL, StopsLevel check, write-ahead intent, and filling fallback."""
        # Rule 6: Re-read execution_mode immediately before order_send
        fresh_mode = _read_fresh_execution_mode(db)
        if fresh_mode == "HALTED":
            return ExecutionResult(
                ok=False,
                status="MODE_HALTED",
                symbol=symbol,
                message="Manual order aborted: execution_mode is HALTED.",
            )
        if sl <= 0:
            return ExecutionResult(
                ok=False,
                status="REJECTED",
                symbol=symbol,
                message="MANDATORY_SL_REQUIRED: Stop-loss must be strictly greater than 0.",
            )
        if not mt5_connector.is_connected:
            return ExecutionResult(
                ok=False,
                status="MT5_OFFLINE",
                symbol=symbol,
                message="MT5 terminal is disconnected. Cannot execute trade.",
            )

        import MetaTrader5 as mt5

        dir_u = order_type.upper()
        deviation = get_default_deviation(symbol)
        eff_idem_key = idempotency_key or f"MANUAL:{account_type.upper()}:{symbol}:{uuid.uuid4().hex[:16]}"
        comment_hash = make_order_comment_hash(eff_idem_key)
        wa_ledger_id = self._write_ahead_submitting_row(
            db,
            account_type=account_type,
            symbol=symbol,
            magic=999999,
            mode="MANUAL",
            direction=dir_u,
            lots=lots,
            entry=0.0,
            sl=sl,
            tp1=float(tp or 0.0),
            tp2=float(tp or 0.0),
            is_limit_order=False,
            idempotency_key=eff_idem_key,
            comment_hash=comment_hash,
            signal_source="MANUAL_PORTAL",
        )

        def _send():
            if not mt5.terminal_info():
                return False, "MT5 terminal not initialized", None

            target_sym = resolve_mt5_symbol(symbol)
            mt5.symbol_select(target_sym, True)
            tick = mt5.symbol_info_tick(target_sym)
            info = mt5.symbol_info(target_sym)
            if not tick or not info:
                return False, f"Could not retrieve live price tick for {target_sym}", None

            is_buy = dir_u == "BUY"
            price = tick.ask if is_buy else tick.bid
            order_action = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
            digits = int(getattr(info, "digits", 2) or 2)
            point = float(getattr(info, "point", 10 ** -digits) or (10 ** -digits))
            stops_level = int(getattr(info, "trade_stops_level", getattr(info, "stops_level", 0)) or 0)
            min_stop_dist = stops_level * point

            if is_buy and sl >= price:
                return False, f"Invalid BUY geometry: SL ({sl}) must be strictly below current Ask ({price})", None
            if not is_buy and sl <= price:
                return False, f"Invalid SELL geometry: SL ({sl}) must be strictly above current Bid ({price})", None
            if min_stop_dist > 0 and abs(price - sl) < min_stop_dist:
                return False, f"Stop Loss is closer than broker minimum StopsLevel ({stops_level} pts).", None

            tp_val = float(tp) if tp and tp > 0 else 0.0
            if tp_val > 0:
                if is_buy and tp_val <= price:
                    return False, f"Invalid BUY geometry: TP ({tp_val}) must be strictly above current Ask ({price})", None
                if not is_buy and tp_val >= price:
                    return False, f"Invalid SELL geometry: TP ({tp_val}) must be strictly below current Bid ({price})", None
                if min_stop_dist > 0 and abs(tp_val - price) < min_stop_dist:
                    return False, f"Take Profit is closer than broker minimum StopsLevel ({stops_level} pts).", None

            vol_min = float(getattr(info, "volume_min", 0.01) or 0.01)
            vol_max = float(getattr(info, "volume_max", 100.0) or 100.0)
            vol_step = float(getattr(info, "volume_step", 0.01) or 0.01)
            step_dec = Decimal(str(vol_step))
            norm_lots = float((Decimal(str(lots)) // step_dec) * step_dec)
            norm_lots = max(vol_min, min(norm_lots, vol_max))

            primary_filling = select_filling_mode(mt5, info)
            req = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": target_sym,
                "volume": float(norm_lots),
                "type": order_action,
                "price": round(float(price), digits),
                "sl": round(float(sl), digits),
                "tp": round(tp_val, digits) if tp_val > 0 else 0.0,
                "deviation": deviation,
                "magic": 999999,
                "comment": f"MAN|{comment_hash}"[:31],
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": primary_filling,
            }

            res = mt5.order_send(req)
            if res and res.retcode not in (mt5.TRADE_RETCODE_DONE, 10009, 10010):
                for alt_fill in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
                    if alt_fill == primary_filling:
                        continue
                    req["type_filling"] = alt_fill
                    res = mt5.order_send(req)
                    if res and res.retcode in (mt5.TRADE_RETCODE_DONE, 10009, 10010):
                        break

            if res is None:
                return False, "Order send returned None from MT5", None
            if res.retcode in (mt5.TRADE_RETCODE_DONE, 10009, 10010):
                return True, "Executed successfully", {
                    "symbol": target_sym,
                    "order": res.order,
                    "deal": res.deal,
                    "volume": res.volume,
                    "price": res.price,
                    "sl": req["sl"],
                    "tp": req["tp"],
                    "req": req,
                }
            return False, f"MT5 order rejected (retcode {res.retcode}): {res.comment}", None

        ok, msg, res_data = await mt5_actor.execute(PriorityLevel.P1_POSITIONS, _send)
        if not ok or not res_data:
            if wa_ledger_id is not None and db is not None:
                wa_row = db.query(TradeLedger).filter_by(id=wa_ledger_id).first()
                if wa_row and wa_row.status == "SUBMITTING":
                    wa_row.status = "FAILED"
                    wa_row.exit_reason = "MANUAL_REJECTED"
                    db.commit()
            return ExecutionResult(
                ok=False,
                status="REJECTED",
                symbol=symbol,
                ledger_id=wa_ledger_id,
                idempotency_key=eff_idem_key,
                order_comment_hash=comment_hash,
                message=msg,
            )

        if wa_ledger_id is not None and db is not None:
            try:
                wa_row = db.query(TradeLedger).filter_by(id=wa_ledger_id).first()
                if wa_row is not None:
                    wa_row.position_id = int(res_data.get("order") or 0)
                    wa_row.order_ticket = int(res_data.get("order") or 0)
                    wa_row.status = "OPEN"
                    wa_row.entry_price = Decimal(str(round(float(res_data.get("price") or 0.0), 6)))
                    wa_row.lots = Decimal(str(round(float(res_data.get("volume") or lots), 4)))
                    wa_row.initial_lots = Decimal(str(round(float(res_data.get("volume") or lots), 4)))
                    wa_row.sl = Decimal(str(round(float(res_data.get("sl") or sl), 6)))
                    wa_row.initial_sl = Decimal(str(round(float(res_data.get("sl") or sl), 6)))
                    wa_row.tp2 = Decimal(str(round(float(res_data.get("tp") or (tp or 0.0)), 6)))
                    db.commit()
            except Exception as db_exc:
                logger.error(f"Manual post-send DB update failed for #{wa_ledger_id}: {db_exc}")
                try:
                    db.rollback()
                except Exception:
                    pass

        return ExecutionResult(
            ok=True,
            status="EXECUTED",
            ticket=int(res_data.get("order") or 0),
            deal=int(res_data.get("deal") or 0),
            symbol=str(res_data.get("symbol") or symbol),
            fill_price=float(res_data.get("price") or 0.0),
            lots=float(res_data.get("volume") or lots),
            final_sl=float(res_data.get("sl") or sl),
            final_tp=float(res_data.get("tp") or (tp or 0.0)),
            message=msg,
            raw_request=res_data.get("req"),
            ledger_id=wa_ledger_id,
            idempotency_key=eff_idem_key,
            order_comment_hash=comment_hash,
        )


order_executor = OrderExecutor()
