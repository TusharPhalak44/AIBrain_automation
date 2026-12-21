"""Historical Deals Reconciler & Net PnL Accounting Service.

Groups MT5 closed deals by position_id, reconciles fees (spread, commission, swap),
updates TradeLedger, dispatches notifications, and spools offline if MySQL is unavailable.
"""

import asyncio
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import inspect
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc, broker_epoch_to_utc, compute_broker_offset_sec
from backend.app.core.watchdog import watchdog
from backend.app.db.session import SessionLocal
from backend.app.db.models import TradeLedger
from backend.app.mt5_bridge.mt5_actor import mt5_actor, PriorityLevel
from backend.app.mt5_bridge.connector import mt5_connector

logger = logging.getLogger(__name__)


def parse_broker_stop(comment: str) -> Optional[float]:
    """Stop price from the broker's stop-out deal comment, e.g. '[sl 45555.88]'."""
    m = re.search(r"\[sl\s+([0-9]+(?:\.[0-9]+)?)\]", comment or "", re.IGNORECASE)
    return float(m.group(1)) if m and float(m.group(1)) > 0 else None


def compute_immutable_r_multiple(
    trade: TradeLedger,
    total_net_usd: float,
    exit_price: float,
    db: Optional[Session] = None,
) -> Decimal:
    """
    Compute R-multiple strictly against immutable initial_sl (never modified breakeven SL).
    Uses Net_PnL / Initial_Risk_USD when instrument specs are known, falling back to price ratio.
    """
    ref_sl = float(trade.initial_sl if getattr(trade, "initial_sl", None) and float(trade.initial_sl) > 0 else (trade.sl or 0))
    entry_p = float(trade.entry_price or 0)
    if ref_sl <= 0 or entry_p <= 0:
        return Decimal("0.00")

    init_risk_price = abs(entry_p - ref_sl)
    if init_risk_price <= 0:
        return Decimal("0.00")

    init_lots = float(trade.initial_lots or trade.lots or 0.01)
    if db is not None and total_net_usd != 0.0:
        try:
            from backend.app.db.models import TradingPairBot
            clean = (trade.symbol or "").rstrip("#")
            pair = (
                db.query(TradingPairBot)
                .filter((TradingPairBot.symbol == trade.symbol) | (TradingPairBot.symbol == clean) | (TradingPairBot.symbol == f"{clean}#"))
                .first()
            )
            if pair and float(pair.tick_size or 0) > 0 and float(pair.tick_value or 0) > 0:
                ticks_at_risk = init_risk_price / float(pair.tick_size)
                init_risk_usd = ticks_at_risk * float(pair.tick_value) * init_lots
                if init_risk_usd > 0:
                    return Decimal(str(round(total_net_usd / init_risk_usd, 2)))
        except Exception:
            pass

    gain_price = (exit_price - entry_p) if trade.direction == "BUY" else (entry_p - exit_price)
    return Decimal(str(round(gain_price / init_risk_price, 2)))


def classify_exit_reason(
    reason_code: int,
    profit: float,
    comment: str = "",
    entry_price: float = 0.0,
    exit_price: float = 0.0,
    direction: str = "BUY",
) -> str:
    """Classify MT5 ENUM_DEAL_REASON into standard portal exit reason."""
    c_lower = (comment or "").lower()
    if "panic" in c_lower or "kill" in c_lower:
        return "KILL_SWITCH"
    if "reversal_protect" in c_lower:
        return "REVERSAL_PROTECT_EXIT"
    if "adverse_structure" in c_lower:
        return "ADVERSE_STRUCTURE_CUT"

    # MT5 ENUM_DEAL_REASON mapping:
    # 0 = DEAL_REASON_CLIENT
    # 1 = DEAL_REASON_MOBILE
    # 2 = DEAL_REASON_WEB
    # 3 = DEAL_REASON_EXPERT
    # 4 = DEAL_REASON_SL
    # 5 = DEAL_REASON_TP
    # 6 = DEAL_REASON_SO
    if reason_code == 4 or "sl" in c_lower:
        if profit > 0.01:
            return "TRAIL_SL"
        if direction == "BUY" and exit_price > entry_price and entry_price > 0:
            return "TRAIL_SL"
        if direction == "SELL" and exit_price < entry_price and entry_price > 0:
            return "TRAIL_SL"
        return "SL_HIT"
    elif reason_code == 5 or "tp" in c_lower:
        return "TP_HIT"
    elif reason_code == 1:
        return "MANUAL_MOBILE"
    elif reason_code in (0, 2):
        return "MANUAL_TERMINAL"
    elif reason_code == 3:
        if "trail" in c_lower:
            return "TRAIL_SL"
        return "AUTO_RULE_EXIT"
    elif reason_code == 6:
        return "MARGIN_STOP_OUT"

    return "MANUAL_MOBILE"


def reconcile_open_trades_with_mt5(db: Optional[Session] = None) -> Dict[str, Any]:
    """Unified single-reconciler entry point (delegates to DealReconciler; preserves legacy callers/tests)."""
    return deal_reconciler.reconcile_open_and_submitting_sync(db=db)


class DealReconciler:
    """Single Unified Reconciler for SUBMITTING intents, open positions, and closed MT5 deals.

    Consolidates startup catch-up, write-ahead SUBMITTING recovery (by order_comment_hash),
    and the 10-second closed-deal loop into ONE authority with identical PnL/commission accounting
    and strict mt5_actor routing.
    """

    def __init__(self):
        self._running: bool = False
        self._task: Optional[asyncio.Task] = None
        self.telegram_notifier: Optional[Any] = None
        self._alerted_unknown_positions: set[int] = set()

    @staticmethod
    def _dispatch_guardrail_alert(
        *,
        alert_type: str,
        title: str,
        details: str,
        action_taken: str,
        severity: str = "WARNING",
    ) -> None:
        """Dispatch a Telegram system-guardrail alert from either async or sync reconciler paths."""
        try:
            from backend.app.ai_brain.telegram_notifier import telegram_notifier

            res = telegram_notifier.notify_system_guardrail(
                alert_type=alert_type,
                title=title,
                details=details,
                action_taken=action_taken,
                severity=severity,
            )
            if inspect.isawaitable(res):
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(res)
                except RuntimeError:
                    asyncio.run(res)
        except Exception as exc:
            logger.debug(f"Reconciler Telegram guardrail alert note ({alert_type}): {exc}")

    def _adopt_late_fills_and_audit_unknown_ab_positions(
        self,
        db: Session,
        active_account: str,
        live_positions: List[Any],
        live_orders: List[Any],
        now: datetime,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Handle two broker/ledger edge cases:
        1. Late broker fill showing up AFTER the 60s grace window: adopt any live position
           (or pending order) whose AB_ comment hash matches a FAILED/SUBMIT_ORPHANED row ->
           set back to OPEN (or PENDING), link ticket/fields, log health event, and alert Telegram.
        2. Live broker position with an AB_ comment hash that matches NO TradeLedger row ->
           never ignore; log CRITICAL health event and raise a Telegram alert.
        """
        from backend.app.db.models import SystemHealthEvent
        from backend.app.mt5_bridge.order_executor import extract_order_comment_hash

        acc = active_account.upper()
        adopted: List[Dict[str, Any]] = []
        unknown_ab: List[Dict[str, Any]] = []

        # 1. Inspect live broker positions carrying an AB_ hash
        for pos in live_positions or []:
            pos_ticket = int(getattr(pos, "ticket", 0) or 0)
            comment = str(getattr(pos, "comment", "") or "")
            tag = extract_order_comment_hash(comment)
            if not tag:
                continue

            # Check for FAILED / SUBMIT_ORPHANED row with this exact AB_ hash
            orphaned_row = (
                db.query(TradeLedger)
                .filter(
                    TradeLedger.account_type == acc,
                    TradeLedger.order_comment_hash == tag,
                    TradeLedger.status == "FAILED",
                    TradeLedger.exit_reason == "SUBMIT_ORPHANED",
                )
                .first()
            )
            if orphaned_row is not None:
                orphaned_row.status = "OPEN"
                orphaned_row.position_id = pos_ticket
                orphaned_row.order_ticket = pos_ticket
                orphaned_row.exit_reason = None
                entry_p = float(getattr(pos, "price_open", float(orphaned_row.entry_price)) or float(orphaned_row.entry_price))
                vol = float(getattr(pos, "volume", float(orphaned_row.lots)) or float(orphaned_row.lots))
                if entry_p > 0:
                    orphaned_row.entry_price = Decimal(str(round(entry_p, 6)))
                if vol > 0:
                    orphaned_row.lots = Decimal(str(round(vol, 4)))
                    orphaned_row.initial_lots = orphaned_row.lots
                pos_sl = float(getattr(pos, "sl", 0.0) or 0.0)
                if pos_sl > 0:
                    orphaned_row.sl = Decimal(str(round(pos_sl, 6)))
                    if not orphaned_row.initial_sl or float(orphaned_row.initial_sl) <= 0:
                        orphaned_row.initial_sl = orphaned_row.sl
                pos_tp = float(getattr(pos, "tp", 0.0) or 0.0)
                if pos_tp > 0:
                    orphaned_row.tp2 = Decimal(str(round(pos_tp, 6)))

                detail_msg = (
                    f"Late broker fill adopted: live position #{pos_ticket} ({getattr(pos, 'symbol', orphaned_row.symbol)}, "
                    f"{vol} lots @ {entry_p}) matched previously FAILED/SUBMIT_ORPHANED ledger row #{orphaned_row.id} ({tag})."
                )
                db.add(
                    SystemHealthEvent(
                        event_time_utc=now,
                        account_type=acc,
                        component="RECONCILER",
                        severity="WARNING",
                        title="Late Broker Fill Adopted",
                        details_json=json.dumps({
                            "trade_id": orphaned_row.id,
                            "position_id": pos_ticket,
                            "symbol": orphaned_row.symbol,
                            "hash": tag,
                            "reason": detail_msg,
                        }),
                    )
                )
                logger.warning(detail_msg)
                adopted.append({
                    "id": orphaned_row.id,
                    "position_id": pos_ticket,
                    "symbol": orphaned_row.symbol,
                    "status": "OPEN",
                    "hash": tag,
                })
                self._dispatch_guardrail_alert(
                    alert_type="LATE_FILL_ADOPTED",
                    title="Late Broker Fill Adopted into Ledger",
                    details=detail_msg,
                    action_taken=f"Restored ledger row #{orphaned_row.id} FAILED -> OPEN and linked position #{pos_ticket}",
                    severity="WARNING",
                )
                continue

            # Otherwise verify this AB_ position is known in TradeLedger (by position_id or order_comment_hash)
            known = (
                db.query(TradeLedger.id)
                .filter(
                    TradeLedger.account_type == acc,
                    (TradeLedger.position_id == pos_ticket) | (TradeLedger.order_comment_hash == tag),
                )
                .first()
            )
            if known is None:
                sym = str(getattr(pos, "symbol", "UNKNOWN") or "UNKNOWN")
                vol = float(getattr(pos, "volume", 0.0) or 0.0)
                entry_p = float(getattr(pos, "price_open", 0.0) or 0.0)
                detail_msg = (
                    f"Unknown AIBrain position detected on broker: ticket #{pos_ticket} ({sym}, {vol} lots @ {entry_p}) "
                    f"carries comment hash {tag} ('{comment}') with NO matching TradeLedger row on {acc}."
                )
                unknown_entry = {
                    "position_id": pos_ticket,
                    "symbol": sym,
                    "lots": vol,
                    "entry_price": entry_p,
                    "hash": tag,
                    "comment": comment,
                }
                unknown_ab.append(unknown_entry)
                logger.critical(detail_msg)

                if pos_ticket not in self._alerted_unknown_positions:
                    self._alerted_unknown_positions.add(pos_ticket)
                    db.add(
                        SystemHealthEvent(
                            event_time_utc=now,
                            account_type=acc,
                            component="RECONCILER",
                            severity="CRITICAL",
                            title="Unknown AB_ Position Detected on Broker",
                            details_json=json.dumps(unknown_entry),
                        )
                    )
                    self._dispatch_guardrail_alert(
                        alert_type="UNKNOWN_AB_POSITION",
                        title="CRITICAL: Unknown AB_ Position on Broker",
                        details=detail_msg,
                        action_taken="Manual operator inspection required immediately (position not auto-closed)",
                        severity="CRITICAL",
                    )

        # 2. Also adopt late pending orders whose AB_ hash matches a FAILED/SUBMIT_ORPHANED row
        for order in live_orders or []:
            ord_ticket = int(getattr(order, "ticket", 0) or 0)
            comment = str(getattr(order, "comment", "") or "")
            tag = extract_order_comment_hash(comment)
            if not tag:
                continue
            orphaned_row = (
                db.query(TradeLedger)
                .filter(
                    TradeLedger.account_type == acc,
                    TradeLedger.order_comment_hash == tag,
                    TradeLedger.status == "FAILED",
                    TradeLedger.exit_reason == "SUBMIT_ORPHANED",
                )
                .first()
            )
            if orphaned_row is not None:
                orphaned_row.status = "PENDING"
                orphaned_row.order_ticket = ord_ticket
                orphaned_row.position_id = ord_ticket
                orphaned_row.exit_reason = None
                detail_msg = (
                    f"Late pending order adopted: order #{ord_ticket} ({orphaned_row.symbol}) "
                    f"matched previously FAILED/SUBMIT_ORPHANED ledger row #{orphaned_row.id} ({tag})."
                )
                db.add(
                    SystemHealthEvent(
                        event_time_utc=now,
                        account_type=acc,
                        component="RECONCILER",
                        severity="WARNING",
                        title="Late Pending Order Adopted",
                        details_json=json.dumps({
                            "trade_id": orphaned_row.id,
                            "order_ticket": ord_ticket,
                            "symbol": orphaned_row.symbol,
                            "hash": tag,
                        }),
                    )
                )
                logger.warning(detail_msg)
                adopted.append({
                    "id": orphaned_row.id,
                    "order_ticket": ord_ticket,
                    "symbol": orphaned_row.symbol,
                    "status": "PENDING",
                    "hash": tag,
                })
                self._dispatch_guardrail_alert(
                    alert_type="LATE_FILL_ADOPTED",
                    title="Late Broker Pending Order Adopted",
                    details=detail_msg,
                    action_taken=f"Restored ledger row #{orphaned_row.id} FAILED -> PENDING (#{ord_ticket})",
                    severity="WARNING",
                )

        if adopted or unknown_ab:
            db.commit()
        return adopted, unknown_ab

    def _reconcile_submitting_rows(
        self,
        db: Session,
        active_account: str,
        live_positions: List[Any],
        live_orders: List[Any],
        recent_deals: List[Any],
        now: datetime,
        orphan_grace_sec: int = 60,
    ) -> List[Dict[str, Any]]:
        """Recover write-ahead `SUBMITTING` rows after crash/DB failure by matching order_comment_hash."""
        from backend.app.mt5_bridge.order_executor import extract_order_comment_hash, make_order_comment_hash

        submitting_rows = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.status == "SUBMITTING",
                TradeLedger.account_type == active_account.upper(),
            )
            .all()
        )
        if not submitting_rows:
            return []

        pos_by_hash: Dict[str, Any] = {}
        for p in live_positions or []:
            tag = extract_order_comment_hash(getattr(p, "comment", ""))
            if tag:
                pos_by_hash[tag] = p

        ord_by_hash: Dict[str, Any] = {}
        for o in live_orders or []:
            tag = extract_order_comment_hash(getattr(o, "comment", ""))
            if tag:
                ord_by_hash[tag] = o

        deals_by_hash: Dict[str, List[Any]] = {}
        for d in recent_deals or []:
            c = d.get("comment", "") if isinstance(d, dict) else getattr(d, "comment", "")
            tag = extract_order_comment_hash(c)
            if tag:
                deals_by_hash.setdefault(tag, []).append(d)

        recovered: List[Dict[str, Any]] = []
        for row in submitting_rows:
            tag = row.order_comment_hash or (
                make_order_comment_hash(row.idempotency_key) if row.idempotency_key else None
            )
            if tag and tag in pos_by_hash:
                pos = pos_by_hash[tag]
                row.position_id = int(getattr(pos, "ticket", 0) or 0)
                row.order_ticket = int(getattr(pos, "ticket", 0) or 0)
                row.status = "OPEN"
                row.entry_price = Decimal(str(round(float(getattr(pos, "price_open", float(row.entry_price)) or float(row.entry_price)), 6)))
                row.lots = Decimal(str(round(float(getattr(pos, "volume", float(row.lots)) or float(row.lots)), 4)))
                row.initial_lots = row.lots
                if float(getattr(pos, "sl", 0.0) or 0.0) > 0:
                    row.sl = Decimal(str(round(float(pos.sl), 6)))
                    if not row.initial_sl or float(row.initial_sl) <= 0:
                        row.initial_sl = row.sl
                if float(getattr(pos, "tp", 0.0) or 0.0) > 0:
                    row.tp2 = Decimal(str(round(float(pos.tp), 6)))
                recovered.append({"id": row.id, "position_id": row.position_id, "status": "OPEN", "hash": tag})
                logger.warning(f"Write-ahead recovery linked SUBMITTING row #{row.id} ({tag}) -> live position #{row.position_id}")
            elif tag and tag in ord_by_hash:
                o = ord_by_hash[tag]
                row.order_ticket = int(getattr(o, "ticket", 0) or 0)
                row.position_id = row.order_ticket
                row.status = "PENDING"
                recovered.append({"id": row.id, "order_ticket": row.order_ticket, "status": "PENDING", "hash": tag})
                logger.warning(f"Write-ahead recovery linked SUBMITTING row #{row.id} ({tag}) -> pending order #{row.order_ticket}")
            elif tag and tag in deals_by_hash:
                d_list = deals_by_hash[tag]
                first_d = d_list[0]
                pid = int((first_d.get("position_id") if isinstance(first_d, dict) else getattr(first_d, "position_id", 0)) or 0)
                price = float((first_d.get("price") if isinstance(first_d, dict) else getattr(first_d, "price", 0.0)) or 0.0)
                row.position_id = pid
                row.order_ticket = pid
                if price > 0:
                    row.entry_price = Decimal(str(round(price, 6)))
                row.status = "OPEN"  # Hand off to closed-deal reconciliation in the same cycle
                recovered.append({"id": row.id, "position_id": pid, "status": "OPEN_FROM_DEAL", "hash": tag})
                logger.warning(f"Write-ahead recovery linked SUBMITTING row #{row.id} ({tag}) -> deal position #{pid}")
            else:
                opened = row.opened_at_utc
                if opened and opened.tzinfo is None:
                    opened = opened.replace(tzinfo=timezone.utc)
                age_sec = (now - opened).total_seconds() if opened else orphan_grace_sec + 1
                if age_sec >= orphan_grace_sec:
                    row.status = "FAILED"
                    row.exit_reason = "SUBMIT_ORPHANED"
                    recovered.append({"id": row.id, "status": "FAILED", "hash": tag})
                    logger.warning(f"Marked stale SUBMITTING row #{row.id} ({tag}) FAILED after {int(age_sec)}s with no broker match.")

        if recovered:
            db.commit()
        return recovered

    def reconcile_open_and_submitting_sync(
        self,
        db: Optional[Session] = None,
        orphan_grace_sec: int = 60,
    ) -> Dict[str, Any]:
        """Single unified reconciliation pass (all MT5 calls strictly via mt5_actor.execute_sync)."""
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            def _fetch_broker_state():
                import MetaTrader5 as mt5
                if not mt5.terminal_info():
                    return None
                _pos = mt5.positions_get()
                if _pos is None:
                    # None = MT5 call failed (IPC/reconnect), NOT "no positions". Treating it as empty
                    # would mark every OPEN ledger row CLOSED while positions still exist on the broker.
                    return None
                live_pos = list(_pos)
                live_ord = list(mt5.orders_get() or []) if hasattr(mt5, "orders_get") else []
                from_dt = datetime.now(timezone.utc) - timedelta(days=3)
                to_dt = datetime.now(timezone.utc) + timedelta(days=1)
                try:
                    raw_hist = list(mt5.history_deals_get(from_dt, to_dt) or [])
                except Exception:
                    raw_hist = []
                return live_pos, live_ord, raw_hist

            broker_state = mt5_actor.execute_sync(_fetch_broker_state)
            if broker_state is None:
                return {"status": "SKIPPED", "reason": "MT5 terminal offline", "reconciled_count": 0, "recovered_submitting": []}

            live_positions, live_orders, raw_hist = broker_state
            live_pos_ids = {int(p.ticket) for p in live_positions}

            from backend.app.db.models import AppSettings
            _st = db.query(AppSettings).filter_by(id=1).first()
            _active_acc = (_st.active_account_type if _st and _st.active_account_type else "DEMO").upper()
            now = now_utc()

            # 1. Recover any write-ahead SUBMITTING rows first so they participate in open/closed reconciliation
            recovered_submitting = self._reconcile_submitting_rows(
                db=db,
                active_account=_active_acc,
                live_positions=live_positions,
                live_orders=live_orders,
                recent_deals=raw_hist,
                now=now,
                orphan_grace_sec=orphan_grace_sec,
            )

            # 1b. Adopt late broker fills matching FAILED/SUBMIT_ORPHANED rows & alert on unknown AB_ positions
            adopted_late_fills, unknown_ab_positions = self._adopt_late_fills_and_audit_unknown_ab_positions(
                db=db,
                active_account=_active_acc,
                live_positions=live_positions,
                live_orders=live_orders,
                now=now,
            )

            # 2. Fetch DB trades marked OPEN or PARTIAL_TP1 strictly for the connected account (excludes PAPER)
            open_db_trades = (
                db.query(TradeLedger)
                .filter(
                    TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]),
                    TradeLedger.account_type == _active_acc,
                )
                .all()
            )

            reconciled_trades: List[Dict[str, Any]] = []
            offset_sec = compute_broker_offset_sec()

            for trade in open_db_trades:
                pos_id = trade.position_id
                if pos_id in live_pos_ids:
                    live_p = next((p for p in live_positions if int(p.ticket) == int(pos_id)), None)
                    if live_p:
                        live_vol = float(live_p.volume)
                        curr_lots = float(trade.lots)
                        init_lots = float(trade.initial_lots or trade.lots)
                        if live_vol < init_lots and live_vol < curr_lots:
                            trade.lots = Decimal(str(live_vol))
                            trade.status = "PARTIAL_TP1"
                            db.commit()
                        # The EA backstop or the operator can move the stop too: the broker's stop is the true one
                        live_sl = round(float(getattr(live_p, "sl", 0.0) or 0.0), 6)
                        if live_sl > 0 and abs(live_sl - float(trade.sl or 0.0)) > 1e-6:
                            if not trade.initial_sl or float(trade.initial_sl) <= 0:
                                trade.initial_sl = trade.sl
                            trade.sl = Decimal(str(live_sl))
                            db.commit()
                    continue

                # Position no longer open on broker -> fetch position deals strictly through mt5_actor
                def _fetch_pos_deals(pid=pos_id):
                    import MetaTrader5 as mt5
                    deals = mt5.history_deals_get(position=pid)
                    still_open = bool(mt5.positions_get(ticket=pid))
                    out_codes = (getattr(mt5, "DEAL_ENTRY_OUT", 1), getattr(mt5, "DEAL_ENTRY_INOUT", 2))
                    return list(deals or []), out_codes, still_open

                deals, out_codes, still_open = mt5_actor.execute_sync(_fetch_pos_deals)
                if still_open:
                    # Position re-appeared on a direct ticket lookup: never report it CLOSED.
                    continue
                exit_deals = [d for d in deals if getattr(d, "entry", None) in out_codes] if deals else []

                if exit_deals:
                    total_gross = sum(float(getattr(d, "profit", 0.0) or 0.0) for d in deals)
                    total_comm = sum(float(getattr(d, "commission", 0.0) or 0.0) + float(getattr(d, "fee", 0.0) or 0.0) for d in deals)
                    total_swap = sum(float(getattr(d, "swap", 0.0) or 0.0) for d in deals)
                    total_net = total_gross + total_comm + total_swap

                    last_deal = exit_deals[-1]
                    exit_price = float(getattr(last_deal, "price", 0.0) or 0.0)
                    reason_code = int(getattr(last_deal, "reason", 0) or 0)
                    comment = str(getattr(last_deal, "comment", "") or "")

                    exit_reason = classify_exit_reason(
                        reason_code=reason_code,
                        profit=total_gross,
                        comment=comment,
                        entry_price=float(trade.entry_price),
                        exit_price=exit_price,
                        direction=trade.direction,
                    )

                    closed_at = broker_epoch_to_utc(int(getattr(last_deal, "time", int(now.timestamp()))), offset_sec)
                    opened = trade.opened_at_utc
                    if opened and opened.tzinfo is None:
                        opened = opened.replace(tzinfo=timezone.utc)
                    if opened and closed_at < opened:
                        closed_at = opened + timedelta(seconds=1)
                    if closed_at > now:
                        closed_at = now

                    r_mult = compute_immutable_r_multiple(trade, total_net, exit_price, db=db)

                    trade.status = "CLOSED"
                    trade.exit_price = Decimal(str(exit_price))
                    trade.gross_pnl = Decimal(str(round(total_gross, 2)))
                    trade.commission = Decimal(str(round(total_comm, 2)))
                    trade.swap = Decimal(str(round(total_swap, 2)))
                    trade.net_pnl = Decimal(str(round(total_net, 2)))
                    trade.r_multiple = r_mult
                    trade.exit_reason = exit_reason
                    trade.closed_at_utc = closed_at
                    final_sl = parse_broker_stop(comment)
                    if final_sl is not None:
                        if not trade.initial_sl or float(trade.initial_sl) <= 0:
                            trade.initial_sl = trade.sl
                        trade.sl = Decimal(str(final_sl))

                    reconciled_trades.append({
                        "id": trade.id,
                        "position_id": pos_id,
                        "symbol": trade.symbol,
                        "exit_price": exit_price,
                        "net_pnl": total_net,
                        "exit_reason": exit_reason,
                        "closed_at": closed_at.isoformat(),
                    })
                else:
                    trade.status = "CLOSED"
                    trade.exit_reason = "MANUAL_MOBILE"
                    opened = trade.opened_at_utc
                    if opened and opened.tzinfo is None:
                        opened = opened.replace(tzinfo=timezone.utc)
                    fallback_closed_at = opened + timedelta(minutes=15) if opened else now
                    if fallback_closed_at > now:
                        fallback_closed_at = now
                    trade.closed_at_utc = fallback_closed_at
                    trade.exit_price = trade.entry_price
                    trade.gross_pnl = Decimal("0.00")
                    trade.commission = Decimal("0.00")
                    trade.swap = Decimal("0.00")
                    trade.net_pnl = Decimal("0.00")
                    trade.r_multiple = Decimal("0.00")

                    reconciled_trades.append({
                        "id": trade.id,
                        "position_id": pos_id,
                        "symbol": trade.symbol,
                        "exit_price": float(trade.entry_price),
                        "net_pnl": 0.0,
                        "exit_reason": "MANUAL_MOBILE",
                        "closed_at": fallback_closed_at.isoformat(),
                    })

            db.commit()
            logger.info(
                f"Unified reconciler: recovered {len(recovered_submitting)} SUBMITTING, "
                f"reconciled {len(reconciled_trades)} orphaned trades. Open remaining in MT5: {len(live_pos_ids)}"
            )

            if len(reconciled_trades) > 1:
                try:
                    from backend.app.ai_brain.telegram_notifier import telegram_notifier
                    total_net = sum(t.get("net_pnl", 0.0) for t in reconciled_trades)
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(
                            telegram_notifier.notify_reconciliation_batch(
                                reconciled_count=len(reconciled_trades),
                                total_net_pnl=total_net,
                                open_remaining=len(live_pos_ids),
                            )
                        )
                    except RuntimeError:
                        pass
                except Exception as te:
                    logger.debug(f"Could not dispatch startup reconciliation Telegram summary: {te}")

            return {
                "status": "SUCCESS",
                "reconciled_count": len(reconciled_trades),
                "reconciled_trades": reconciled_trades,
                "recovered_submitting": recovered_submitting,
                "adopted_late_fills": adopted_late_fills,
                "unknown_ab_positions": unknown_ab_positions,
                "open_remaining_count": len(live_pos_ids),
            }
        except Exception as e:
            logger.error(f"Error in unified reconciler: {e}", exc_info=True)
            return {"status": "ERROR", "message": str(e), "reconciled_count": 0, "recovered_submitting": []}
        finally:
            if close_db:
                db.close()

    async def reconcile_all(self, days: int = 3) -> Dict[str, Any]:
        """Single async unified reconciliation pass: SUBMITTING recovery + orphaned opens + closed deals + divergence check."""
        from backend.app.core.hardening import check_ledger_broker_divergence

        with SessionLocal() as db:
            open_res = self.reconcile_open_and_submitting_sync(db=db)
        recent = await self.reconcile_recent_deals(days=days)
        divergence_res = None
        try:
            with SessionLocal() as db:
                divergence_res = await check_ledger_broker_divergence(db, send_alert=True)
        except Exception as div_exc:
            logger.debug(f"Reconcile divergence check note: {div_exc}")
        return {
            **open_res,
            "recent_deals_reconciled": len(recent),
            "divergence": divergence_res,
        }

    async def reconcile_recent_deals(self, days: int = 7) -> List[Dict[str, Any]]:
        """Fetch closed deals from MT5 history and reconcile with MySQL TradeLedger."""
        import MetaTrader5 as mt5

        from_date = datetime.now(timezone.utc) - timedelta(days=days)
        to_date = datetime.now(timezone.utc) + timedelta(days=1)

        def _fetch():
            deals = mt5.history_deals_get(from_date, to_date)
            live_pos = mt5.positions_get()
            open_map = {int(p.ticket): float(p.volume) for p in live_pos} if live_pos else {}
            deals_list = [d._asdict() for d in deals] if deals is not None else []
            return deals_list, open_map

        raw_deals, live_open_map = await mt5_actor.execute(PriorityLevel.P1_POSITIONS, _fetch)
        if not raw_deals:
            return []

        # Group exit deals (ENTRY_OUT or ENTRY_INOUT) by position_id
        closed_groups: Dict[int, List[Dict[str, Any]]] = {}
        entry_groups: Dict[int, List[Dict[str, Any]]] = {}
        for d in raw_deals:
            pos_id = d.get("position_id")
            if not pos_id:
                continue
            # 1 = DEAL_ENTRY_OUT, 2 = DEAL_ENTRY_INOUT
            if d.get("entry") in (1, 2):
                closed_groups.setdefault(pos_id, []).append(d)
            elif d.get("entry") == 0:
                entry_groups.setdefault(pos_id, []).append(d)

        reconciled = []
        for pos_id, deals in closed_groups.items():
            # If the position is STILL open on MT5 (e.g. partial close at TP1), do NOT mark CLOSED!
            if int(pos_id) in live_open_map:
                try:
                    with SessionLocal() as db:
                        trade = db.query(TradeLedger).filter_by(position_id=pos_id).first()
                        if trade and trade.status == "OPEN":
                            trade.status = "PARTIAL_TP1"
                            trade.lots = Decimal(str(live_open_map[int(pos_id)]))
                            db.commit()
                except Exception as pe:
                    logger.debug(f"Partial-TP1 open sync note for #{pos_id}: {pe}")
                continue
            res = self.process_position_deals(pos_id, deals, entry_deals=entry_groups.get(pos_id))
            if res:
                reconciled.append(res)

        return reconciled

    def process_position_deals(
        self,
        pos_id: int,
        deals: List[Dict[str, Any]],
        entry_deals: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Aggregate multiple partial exit deals for a single position_id."""
        if not deals:
            return None

        # [FIX] Include the entry deal's commission/fee. Only exit deals were summed here while
        # reconcile_open_trades_with_mt5 sums all deals, so the two reconcilers wrote different net P&L
        # for the same trade depending on which one ran first (this one runs every 10s, so it usually won).
        all_deals = list(deals) + list(entry_deals or [])
        total_gross = sum(d.get("profit", 0.0) for d in all_deals)
        total_comm = sum(d.get("commission", 0.0) + d.get("fee", 0.0) for d in all_deals)
        total_swap = sum(d.get("swap", 0.0) for d in all_deals)
        total_net = total_gross + total_comm + total_swap

        last_deal = deals[-1]
        exit_price = last_deal.get("price", 0.0)
        symbol = last_deal.get("symbol", "")
        magic = last_deal.get("magic", 0)
        reason_code = last_deal.get("reason", 0)
        comment = last_deal.get("comment", "")
        close_time_epoch = last_deal.get("time", int(now_utc().timestamp()))
        closed_at = broker_epoch_to_utc(close_time_epoch)
        now = now_utc()
        if closed_at > now:
            closed_at = now

        # We will determine initial entry from trade record in DB
        exit_reason = classify_exit_reason(
            reason_code=reason_code,
            profit=total_gross,
            comment=comment,
            exit_price=exit_price,
        )

        deal_summary = {
            "position_id": pos_id,
            "symbol": symbol,
            "magic_number": magic,
            "exit_price": exit_price,
            "gross_pnl": total_gross,
            "commission": total_comm,
            "swap": total_swap,
            "net_pnl": total_net,
            "exit_reason": exit_reason,
            "closed_at_utc": closed_at.isoformat(),
        }

        # If MySQL is unhealthy, spool offline record to disk immediately!
        if not watchdog.db_healthy:
            watchdog.spool_closed_deal(deal_summary)
            return deal_summary

        # Update MySQL TradeLedger
        try:
            with SessionLocal() as db:
                trade = db.query(TradeLedger).filter_by(position_id=pos_id).first()
                if trade:
                    # Update exit reason with full trade context
                    exit_reason = classify_exit_reason(
                        reason_code=reason_code,
                        profit=total_gross,
                        comment=comment,
                        entry_price=float(trade.entry_price),
                        exit_price=exit_price,
                        direction=trade.direction,
                    )
                    deal_summary["exit_reason"] = exit_reason

                    if trade.status != "CLOSED":
                        trade.status = "CLOSED"
                        trade.exit_price = Decimal(str(exit_price))
                        trade.gross_pnl = Decimal(str(round(total_gross, 2)))
                        trade.commission = Decimal(str(round(total_comm, 2)))
                        trade.swap = Decimal(str(round(total_swap, 2)))
                        trade.net_pnl = Decimal(str(round(total_net, 2)))
                        trade.exit_reason = exit_reason

                        opened = trade.opened_at_utc
                        if opened and opened.tzinfo is None:
                            opened = opened.replace(tzinfo=timezone.utc)
                        if opened and closed_at < opened:
                            closed_at = opened + timedelta(seconds=1)
                        trade.closed_at_utc = closed_at

                        # Immutable R-Multiple strictly against initial_sl
                        trade.r_multiple = compute_immutable_r_multiple(trade, total_net, exit_price, db=db)

                        db.commit()
                        logger.info(f"Reconciled trade #{pos_id}: Net PnL ${total_net:.2f} ({exit_reason})")

                        # Phase 3.1: Attach realized outcome to feature store row
                        try:
                            from backend.app.ai_brain.learning.feature_store import update_feature_outcome
                            update_feature_outcome(
                                db=db,
                                trade_ledger_id=trade.id,
                                realized_r=float(trade.r_multiple) if trade.r_multiple is not None else None,
                                realized_pnl_usd=float(total_net),
                                exit_reason=exit_reason,
                                commit=True,
                            )
                        except Exception as _uf_err:
                            logger.debug(f"Feature outcome update note for trade #{trade.id}: {_uf_err}")

                        # Trigger closed-loop pattern learning & SL-hit postmortem hooks
                        try:
                            from backend.app.ai_brain.forensic_learner import forensic_learner
                            forensic_learner.update_pattern_memory_on_trade_close(trade.id, db)
                            if exit_reason == "SL_HIT":
                                forensic_learner.run_sl_hit_postmortem(trade.id, db)
                        except Exception as fe:
                            logger.warning(f"Error updating pattern memory or running SL postmortem for trade #{trade.id}: {fe}")

                        # Dispatch Telegram alert if notifier configured
                        if self.telegram_notifier:
                            asyncio.create_task(
                                self.telegram_notifier(trade, deal_summary)
                            )

                        # Broadcast real-time Epoch KPI update over WebSocket (only when loop is active)
                        try:
                            loop = asyncio.get_running_loop()
                            from backend.app.api.websocket import broadcast_epoch_kpis
                            loop.create_task(broadcast_epoch_kpis(account_type=trade.account_type))
                        except RuntimeError:
                            pass
                        except Exception:
                            pass
                else:
                    # External or manual trade not previously recorded
                    # Note: On a closing deal (DEAL_ENTRY_OUT), DEAL_TYPE_SELL (1) closes a BUY, DEAL_TYPE_BUY (0) closes a SELL
                    from backend.app.db.models import AppSettings
                    st = db.query(AppSettings).filter_by(id=1).first()
                    active_acc = st.active_account_type if st else "DEMO"
                    inferred_dir = "SELL" if last_deal.get("type") == 0 else "BUY"
                    new_trade = TradeLedger(
                        account_type=active_acc,
                        position_id=pos_id,
                        order_ticket=last_deal.get("order", pos_id),
                        symbol=symbol,
                        magic_number=magic,
                        mode="SCALP" if magic == 1001 else ("SWING" if magic == 2001 else "MANUAL"),
                        direction=inferred_dir,
                        status="CLOSED",
                        lots=Decimal(str(last_deal.get("volume", 0.01))),
                        initial_lots=Decimal(str(last_deal.get("volume", 0.01))),
                        entry_price=Decimal(str(exit_price)),
                        sl=Decimal("0.0"),
                        tp1=Decimal("0.0"),
                        tp2=Decimal("0.0"),
                        exit_price=Decimal(str(exit_price)),
                        gross_pnl=Decimal(str(round(total_gross, 2))),
                        commission=Decimal(str(round(total_comm, 2))),
                        swap=Decimal(str(round(total_swap, 2))),
                        net_pnl=Decimal(str(round(total_net, 2))),
                        exit_reason=exit_reason,
                        opened_at_utc=closed_at,
                        closed_at_utc=closed_at,
                    )
                    db.add(new_trade)
                    db.commit()

        except Exception as e:
            logger.error(f"Failed to commit reconciled trade #{pos_id} to MySQL: {e}")
            watchdog.spool_closed_deal(deal_summary)

        return deal_summary

    async def reconciliation_loop(self) -> None:
        """Single unified periodic background reconciliation loop (every 10 seconds)."""
        logger.info("Unified deal reconciler background loop started.")
        while self._running:
            try:
                await self.reconcile_all(days=3)
            except Exception as e:
                logger.error(f"Error in deal reconciler loop: {e}")
            await asyncio.sleep(10)

    def start(self) -> None:
        """Start periodic background reconciler."""
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self.reconciliation_loop())

    def stop(self) -> None:
        """Stop background reconciler."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info("Deal reconciler stopped.")


deal_reconciler = DealReconciler()

