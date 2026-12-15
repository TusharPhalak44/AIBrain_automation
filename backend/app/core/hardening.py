"""Phase 7 Hardening — Operational Metrics Dashboard, Ledger/Broker Divergence Monitor & Alerting.

Provides:
  1. `collect_operational_metrics(db, window_hours=24)`:
     Orders, fills, rejects, failed/orphaned submissions, deterministic gate-hit counts,
     RiskGovernor status, daily LLM usage, and recent backup status.
  2. `check_ledger_broker_divergence(db, ...)`:
     Compares live MT5 positions (via `mt5_actor`) against `TradeLedger` OPEN/PARTIAL_TP1 rows
     to catch broker-only positions, ledger-only phantoms, naked/mismatched SLs, and lot mismatches.
     Logs `SystemHealthEvent` and dispatches Telegram CRITICAL alerts when divergence is found.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any, Dict, Iterable, List, Optional
from sqlalchemy import desc
from sqlalchemy.orm import Session

from backend.app.ai_brain.usage_tracker import get_daily_llm_usage
from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.core.instruments import get_symbol_spec
from backend.app.core.risk_governor import risk_governor
from backend.app.db.models import (
    AppSettings,
    SystemHealthEvent,
    TradeFeature,
    TradeLedger,
)
from backend.app.mt5_bridge.connector import mt5_connector

logger = logging.getLogger(__name__)

# Hardening Safety Invariant: divergence lasting > 2 consecutive reconcile passes (i.e. >= 3 passes)
# BLOCKS all new entries (not just alerts) until a clean reconcile pass resolves it.
DIVERGENCE_BLOCK_THRESHOLD_PASSES = 2


class DivergenceEntryLock:
    """Tracks consecutive ledger/broker divergence reconcile passes per account and blocks new entries when > 2."""

    def __init__(self) -> None:
        self._state: Dict[str, Dict[str, Any]] = {}

    def record_pass(
        self,
        account_type: str,
        *,
        divergence_detected: bool,
        summary: str = "",
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        acc = (account_type or "DEMO").upper()
        now = now_dt or now_utc()
        cur = self._state.get(acc) or {
            "consecutive_passes": 0,
            "entry_blocked": False,
            "blocked_since_utc": None,
            "last_checked_utc": None,
            "last_summary": "",
        }
        was_blocked = bool(cur["entry_blocked"])
        if divergence_detected:
            cur["consecutive_passes"] = int(cur["consecutive_passes"]) + 1
            cur["last_summary"] = summary
            if cur["consecutive_passes"] > DIVERGENCE_BLOCK_THRESHOLD_PASSES:
                cur["entry_blocked"] = True
                if not cur["blocked_since_utc"]:
                    cur["blocked_since_utc"] = now.isoformat()
        else:
            cur["consecutive_passes"] = 0
            cur["entry_blocked"] = False
            cur["blocked_since_utc"] = None
            cur["last_summary"] = "Synced (0 divergences)"
        cur["last_checked_utc"] = now.isoformat()
        cur["just_blocked"] = bool(cur["entry_blocked"] and not was_blocked)
        cur["just_resolved"] = bool(was_blocked and not cur["entry_blocked"])
        self._state[acc] = cur
        return dict(cur)

    def is_blocked(self, account_type: Optional[str] = None) -> Tuple[bool, str]:
        if account_type:
            cur = self._state.get(account_type.upper())
            if cur and cur.get("entry_blocked"):
                return (
                    True,
                    f"DIVERGENCE_LOCK: New entries blocked on {account_type.upper()} — ledger/broker divergence "
                    f"persisted for {cur['consecutive_passes']} consecutive reconcile passes (> {DIVERGENCE_BLOCK_THRESHOLD_PASSES}). "
                    f"{cur.get('last_summary') or ''}".strip(),
                )
            return False, ""
        # Check any account if unspecified
        for acc, cur in self._state.items():
            if cur.get("entry_blocked"):
                return (
                    True,
                    f"DIVERGENCE_LOCK: New entries blocked on {acc} — ledger/broker divergence "
                    f"persisted for {cur['consecutive_passes']} consecutive reconcile passes (> {DIVERGENCE_BLOCK_THRESHOLD_PASSES}).",
                )
        return False, ""

    def get_status(self, account_type: str = "DEMO") -> Dict[str, Any]:
        acc = (account_type or "DEMO").upper()
        cur = self._state.get(acc) or {
            "consecutive_passes": 0,
            "entry_blocked": False,
            "blocked_since_utc": None,
            "last_checked_utc": None,
            "last_summary": "",
        }
        return {
            "account_type": acc,
            "consecutive_passes": int(cur.get("consecutive_passes", 0)),
            "threshold_passes": DIVERGENCE_BLOCK_THRESHOLD_PASSES,
            "new_entries_blocked": bool(cur.get("entry_blocked", False)),
            "blocked_since_utc": cur.get("blocked_since_utc"),
            "last_checked_utc": cur.get("last_checked_utc"),
            "last_summary": cur.get("last_summary", ""),
        }

    def reset(self, account_type: Optional[str] = None) -> None:
        if account_type:
            self._state.pop(account_type.upper(), None)
        else:
            self._state.clear()


divergence_lock = DivergenceEntryLock()


def _extract_gate_bucket(reason: str) -> str:
    txt = str(reason or "").upper()
    if not txt:
        return "OTHER"
    if "SESSION" in txt or "ROLLOVER" in txt or "POST-NY" in txt or "POST-PIT" in txt:
        return "SESSION"
    if "NEWS" in txt or "BLACKOUT" in txt:
        return "NEWS"
    if "SPREAD" in txt:
        return "SPREAD"
    if "RR" in txt or "GEOMETRY" in txt or "NAKED" in txt:
        return "RR_GEOMETRY"
    if any(k in txt for k in ("DAILY_DD", "WEEKLY_DD", "MONTHLY_DD", "MARGIN", "RISK_CAP", "CONSECUTIVE_LOSS", "HALT", "RISK_GOVERNOR")):
        return "RISK_GOVERNOR"
    if "RULE" in txt or "LEARNED" in txt:
        return "LEARNED_RULE"
    if "HTF" in txt or "COUNTER_TREND" in txt or "BIAS" in txt:
        return "HTF_TREND"
    if "FRIDAY" in txt or "GAP" in txt or "WEEKEND" in txt:
        return "FRIDAY_GAP"
    if any(k in txt for k in ("CORRELATION", "CURRENCY", "PORTFOLIO", "OVERLAP", "COOLDOWN", "1_POSITION")):
        return "PORTFOLIO_OVERLAP"
    return "OTHER"


def _fetch_live_broker_positions() -> Optional[List[Dict[str, Any]]]:
    """Query live MT5 open positions via `mt5_actor` (returns None if MT5 is offline)."""
    if not mt5_connector.is_connected:
        return None
    try:
        from backend.app.mt5_bridge.mt5_actor import mt5_actor

        def _query():
            import MetaTrader5 as mt5
            raw = mt5.positions_get() or []
            out = []
            for p in raw:
                out.append(
                    {
                        "ticket": int(getattr(p, "ticket", 0) or 0),
                        "symbol": str(getattr(p, "symbol", "") or ""),
                        "direction": "BUY" if int(getattr(p, "type", 0) or 0) == 0 else "SELL",
                        "volume": float(getattr(p, "volume", 0.0) or 0.0),
                        "sl": float(getattr(p, "sl", 0.0) or 0.0),
                        "tp": float(getattr(p, "tp", 0.0) or 0.0),
                        "price_open": float(getattr(p, "price_open", 0.0) or 0.0),
                        "profit": float(getattr(p, "profit", 0.0) or 0.0),
                        "magic": int(getattr(p, "magic", 0) or 0),
                        "comment": str(getattr(p, "comment", "") or ""),
                    }
                )
            return out

        return mt5_actor.execute_sync(_query)
    except Exception as exc:
        logger.debug(f"Divergence monitor MT5 positions query note: {exc}")
        return None


async def check_ledger_broker_divergence(
    db: Session,
    *,
    account_type: Optional[str] = None,
    broker_positions_override: Optional[Iterable[Dict[str, Any]]] = None,
    send_alert: bool = True,
) -> Dict[str, Any]:
    """Compare MySQL `TradeLedger` OPEN/PARTIAL_TP1 rows against live MT5 positions.

    Detects:
      - `broker_only`: position open at broker with no matching OPEN/PARTIAL_TP1 ledger row
      - `ledger_only`: ledger row marked OPEN/PARTIAL_TP1 with no live broker position
      - `sl_mismatch`: broker SL is 0 (naked!) or differs from ledger SL by > 2 ticks
      - `volume_mismatch`: broker lot size differs from ledger remaining lots by > 0.001
    """
    now = now_utc()
    st = db.query(AppSettings).filter_by(id=1).first()
    acc = (account_type or (st.active_account_type if st else "DEMO")).upper()

    broker_list = (
        list(broker_positions_override)
        if broker_positions_override is not None
        else _fetch_live_broker_positions()
    )

    ledger_open = (
        db.query(TradeLedger)
        .filter(
            TradeLedger.account_type == acc,
            TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]),
        )
        .all()
    )

    if broker_list is None:
        return {
            "checked_at_utc": now.isoformat(),
            "checked_at_ist": to_ist_str(now),
            "account_type": acc,
            "mt5_online": False,
            "severity": "UNKNOWN",
            "divergence_detected": False,
            "divergence_count": 0,
            "ledger_open_count": len(ledger_open),
            "broker_open_count": 0,
            "broker_only": [],
            "ledger_only": [],
            "sl_mismatches": [],
            "volume_mismatches": [],
            "note": "MT5 offline — live broker comparison skipped.",
        }

    broker_by_ticket: Dict[int, Dict[str, Any]] = {
        int(p.get("ticket", 0)): dict(p) for p in broker_list if int(p.get("ticket", 0)) > 0
    }
    ledger_by_ticket: Dict[int, TradeLedger] = {
        int(t.position_id): t for t in ledger_open if int(t.position_id or 0) > 0
    }

    broker_only: List[Dict[str, Any]] = []
    ledger_only: List[Dict[str, Any]] = []
    sl_mismatches: List[Dict[str, Any]] = []
    volume_mismatches: List[Dict[str, Any]] = []

    for ticket, bpos in broker_by_ticket.items():
        if ticket not in ledger_by_ticket:
            broker_only.append(
                {
                    "ticket": ticket,
                    "symbol": bpos.get("symbol"),
                    "direction": bpos.get("direction"),
                    "volume": bpos.get("volume"),
                    "sl": bpos.get("sl"),
                    "comment": bpos.get("comment", ""),
                }
            )

    for ticket, lrow in ledger_by_ticket.items():
        bpos = broker_by_ticket.get(ticket)
        if bpos is None:
            ledger_only.append(
                {
                    "trade_id": lrow.id,
                    "ticket": ticket,
                    "symbol": lrow.symbol,
                    "direction": lrow.direction,
                    "lots": float(lrow.lots),
                    "status": lrow.status,
                }
            )
            continue

        spec = get_symbol_spec(lrow.symbol)
        tol_sl = max(2.0 * float(spec.tick_size) if spec else 0.0002, 1e-4)
        b_sl = float(bpos.get("sl", 0.0) or 0.0)
        l_sl = float(lrow.sl or 0.0)
        if b_sl <= 0.0 or abs(b_sl - l_sl) > tol_sl:
            sl_mismatches.append(
                {
                    "trade_id": lrow.id,
                    "ticket": ticket,
                    "symbol": lrow.symbol,
                    "ledger_sl": l_sl,
                    "broker_sl": b_sl,
                    "naked_position": b_sl <= 0.0,
                }
            )

        b_vol = float(bpos.get("volume", 0.0) or 0.0)
        l_vol = float(lrow.lots or 0.0)
        if abs(b_vol - l_vol) > 0.001:
            volume_mismatches.append(
                {
                    "trade_id": lrow.id,
                    "ticket": ticket,
                    "symbol": lrow.symbol,
                    "ledger_lots": l_vol,
                    "broker_lots": b_vol,
                }
            )

    div_count = len(broker_only) + len(ledger_only) + len(sl_mismatches) + len(volume_mismatches)
    has_critical = bool(broker_only or ledger_only or any(m["naked_position"] for m in sl_mismatches))
    severity = "CRITICAL" if has_critical else ("WARNING" if div_count > 0 else "OK")
    summary = (
        f"Ledger/Broker divergence on {acc}: "
        f"{len(broker_only)} broker-only, {len(ledger_only)} ledger-only, "
        f"{len(sl_mismatches)} SL mismatch(es), {len(volume_mismatches)} volume mismatch(es)."
        if div_count > 0
        else "Ledger and broker positions synced."
    )

    lock_state = divergence_lock.record_pass(
        acc,
        divergence_detected=div_count > 0,
        summary=summary,
        now_dt=now,
    )
    entries_blocked = bool(lock_state["entry_blocked"])
    if entries_blocked:
        severity = "CRITICAL"

    report = {
        "checked_at_utc": now.isoformat(),
        "checked_at_ist": to_ist_str(now),
        "account_type": acc,
        "mt5_online": True,
        "severity": severity,
        "divergence_detected": div_count > 0,
        "divergence_count": div_count,
        "consecutive_divergence_passes": int(lock_state["consecutive_passes"]),
        "divergence_block_threshold_passes": DIVERGENCE_BLOCK_THRESHOLD_PASSES,
        "new_entries_blocked": entries_blocked,
        "ledger_open_count": len(ledger_open),
        "broker_open_count": len(broker_by_ticket),
        "broker_only": broker_only,
        "ledger_only": ledger_only,
        "sl_mismatches": sl_mismatches,
        "volume_mismatches": volume_mismatches,
    }

    if div_count > 0:
        db.add(
            SystemHealthEvent(
                component="DIVERGENCE_MONITOR",
                severity=severity,
                account_type=acc,
                title=(
                    f"Ledger/Broker Divergence BLOCKED NEW ENTRIES "
                    f"(pass #{lock_state['consecutive_passes']}, {div_count} issue(s))"
                    if entries_blocked
                    else f"Ledger/Broker Divergence (pass #{lock_state['consecutive_passes']}, {div_count} issue(s))"
                ),
                details_json=json.dumps(report),
                event_time_utc=now,
            )
        )
        db.commit()

        if send_alert:
            try:
                from backend.app.ai_brain.telegram_notifier import telegram_notifier

                action_txt = (
                    "NEW ENTRIES HARD-BLOCKED until divergence resolves (>2 reconcile passes)"
                    if entries_blocked
                    else "Run MT5 Reconcile & verify broker positions immediately"
                )
                await telegram_notifier.notify_system_guardrail(
                    alert_type="LEDGER_BROKER_DIVERGENCE_LOCK" if entries_blocked else "LEDGER_BROKER_DIVERGENCE",
                    title=(
                        f"NEW ENTRIES BLOCKED: Ledger/Broker Divergence ({acc})"
                        if entries_blocked
                        else f"Ledger/Broker Divergence Detected ({acc})"
                    ),
                    details=summary,
                    action_taken=action_txt,
                    severity=severity,
                    bypass_dedup=bool(lock_state.get("just_blocked")),
                    bypass_category_check=True,
                )
            except Exception as alert_exc:
                logger.warning(f"Failed sending divergence Telegram alert: {alert_exc}")
    elif lock_state.get("just_resolved"):
        db.add(
            SystemHealthEvent(
                component="DIVERGENCE_MONITOR",
                severity="INFO",
                account_type=acc,
                title=f"Ledger/Broker Divergence Resolved ({acc}) — Entry Lock Cleared",
                details_json=json.dumps(report),
                event_time_utc=now,
            )
        )
        db.commit()

    return report


def collect_operational_metrics(
    db: Session,
    *,
    window_hours: int = 24,
    account_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate operational metrics: orders, rejects, gate hits, divergence history, RiskGovernor & backups."""
    from backend.app.core.backup_restore import list_backups

    now = now_utc()
    since = now - timedelta(hours=max(1, min(24 * 30, int(window_hours))))
    st = db.query(AppSettings).filter_by(id=1).first()
    acc = (account_type or (st.active_account_type if st else "DEMO")).upper()

    # 1. Orders summary from TradeLedger
    recent_trades = (
        db.query(TradeLedger)
        .filter(TradeLedger.opened_at_utc >= since)
        .all()
    )
    status_counts: Counter[str] = Counter()
    account_counts: Counter[str] = Counter()
    gate_hits: Counter[str] = Counter()

    for t in recent_trades:
        st_u = str(t.status or "UNKNOWN").upper()
        status_counts[st_u] += 1
        account_counts[str(t.account_type or "DEMO").upper()] += 1
        if getattr(t, "gate_result_json", None):
            try:
                gr = json.loads(t.gate_result_json)
                if isinstance(gr, dict) and not gr.get("allowed", True):
                    gate_hits[_extract_gate_bucket(gr.get("reason") or gr.get("code") or "")] += 1
            except Exception:
                pass

    # 2. Gate rejections from TradeFeature (`blocked_by_rule_code`)
    blocked_features = (
        db.query(TradeFeature)
        .filter(
            TradeFeature.entry_time_utc >= since,
            TradeFeature.blocked_by_rule_code.isnot(None),
        )
        .all()
    )
    for f in blocked_features:
        code = str(f.blocked_by_rule_code or "").strip()
        if code:
            gate_hits[_extract_gate_bucket(code)] += 1

    # 3. Health events / rejects / divergence alerts
    events = (
        db.query(SystemHealthEvent)
        .filter(SystemHealthEvent.event_time_utc >= since)
        .order_by(desc(SystemHealthEvent.id))
        .limit(200)
        .all()
    )
    severity_counts: Counter[str] = Counter()
    recent_alerts: List[Dict[str, Any]] = []
    for ev in events:
        sev = str(ev.severity or "INFO").upper()
        severity_counts[sev] += 1
        if sev in ("WARNING", "ERROR", "CRITICAL") and len(recent_alerts) < 15:
            recent_alerts.append(
                {
                    "id": ev.id,
                    "component": ev.component,
                    "severity": sev,
                    "title": ev.title,
                    "event_time_utc": ev.event_time_utc.isoformat() if ev.event_time_utc else None,
                    "event_time_ist": to_ist_str(ev.event_time_utc) if ev.event_time_utc else None,
                }
            )
        if ev.component in ("RISK_GOVERNOR", "GATE_CHAIN", "SCHEDULER") and sev in ("WARNING", "CRITICAL"):
            gate_hits[_extract_gate_bucket(ev.title)] += 1

    latest_div_ev = (
        db.query(SystemHealthEvent)
        .filter(SystemHealthEvent.component == "DIVERGENCE_MONITOR")
        .order_by(desc(SystemHealthEvent.id))
        .first()
    )

    rejects_total = (
        int(status_counts.get("FAILED", 0))
        + int(status_counts.get("REJECTED", 0))
        + int(status_counts.get("CANCELLED", 0))
        + sum(gate_hits.values())
    )

    backups = list_backups()

    return {
        "generated_at_utc": now.isoformat(),
        "generated_at_ist": to_ist_str(now),
        "window_hours": int(window_hours),
        "account_type": acc,
        "orders": {
            "total": len(recent_trades),
            "open": int(status_counts.get("OPEN", 0)) + int(status_counts.get("PARTIAL_TP1", 0)),
            "closed": int(status_counts.get("CLOSED", 0)),
            "failed": int(status_counts.get("FAILED", 0)),
            "submitting_stuck": int(status_counts.get("SUBMITTING", 0)),
            "planned": int(status_counts.get("PLANNED", 0)),
            "by_status": dict(status_counts),
            "by_account_type": dict(account_counts),
        },
        "rejects_total": rejects_total,
        "gate_hits": dict(sorted(gate_hits.items(), key=lambda kv: kv[1], reverse=True)),
        "alerts": {
            "by_severity": dict(severity_counts),
            "recent": recent_alerts,
            "last_divergence_event": (
                {
                    "id": latest_div_ev.id,
                    "severity": latest_div_ev.severity,
                    "title": latest_div_ev.title,
                    "event_time_utc": latest_div_ev.event_time_utc.isoformat() if latest_div_ev.event_time_utc else None,
                }
                if latest_div_ev
                else None
            ),
        },
        "risk_governor": risk_governor.get_status(db, account_type=acc),
        "divergence_lock": divergence_lock.get_status(acc),
        "llm_usage_today": get_daily_llm_usage(db),
        "backups": {
            "count": len(backups),
            "latest": backups[0] if backups else None,
        },
    }
