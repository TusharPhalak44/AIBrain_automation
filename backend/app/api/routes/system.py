"""System P&L Epoch Reset ('Start Fresh') & Dashboard KPI Routes."""

from decimal import Decimal
import logging
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.app.core.account_state import account_state_service
from backend.app.core.clock_sync import now_utc, to_ist_str
from backend.app.db.session import get_db
from backend.app.db.models import (
    AppSettings,
    MT5AccountProfile,
    PnlEpoch,
    TradeLedger,
)
from backend.app.db.epoch_utils import (
    compute_epoch_kpis,
    get_pnl_reset_timestamp,
    set_system_setting,
)
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.ai_brain.scheduler import scheduler

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/system", tags=["System & P&L Epochs"])


class ResetPnlRequest(BaseModel):
    reason: Optional[str] = "Manual Start Fresh Reset"
    force_with_open_positions: bool = False


def _get_live_or_profile_equity(db: Session, active_type: str) -> float:
    """Resolve current account equity via AccountState SSOT (never invents balances)."""
    return account_state_service.get_account_state(db=db, account_type=active_type).equity


@router.post("/reset-pnl")
async def reset_pnl_epoch(
    payload: Optional[ResetPnlRequest] = None,
    db: Session = Depends(get_db),
):
    """
    Non-Destructive P&L Epoch Reset ('Start Fresh').
    Preserves all rows in trade_ledger, archives the active PnlEpoch, opens a new epoch
    at UTC_NOW(), updates pnl_reset_timestamp_utc & pnl_baseline_equity_usd, and clears
    any active daily drawdown circuit-breaker pause.
    """
    req = payload or ResetPnlRequest()
    reason = (req.reason or "Manual Start Fresh Reset").strip()[:250]

    # 1. Check live MT5 positions and DB OPEN / PARTIAL_TP1 trades
    open_symbols: List[str] = []
    if mt5_connector.is_connected:
        try:
            from backend.app.mt5_bridge.mt5_actor import mt5_actor

            def _get_live_pos():
                import MetaTrader5 as mt5
                return mt5.positions_get() or []

            live_positions = mt5_actor.execute_sync(_get_live_pos)
            for p in live_positions:
                sym = getattr(p, "symbol", None)
                if sym and sym not in open_symbols:
                    open_symbols.append(sym)
        except Exception as e:
            logger.debug(f"MT5 positions_get check during reset-pnl: {e}")

    db_open = (
        db.query(TradeLedger)
        .filter(TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]))
        .all()
    )
    for t in db_open:
        if t.symbol and t.symbol not in open_symbols:
            open_symbols.append(t.symbol)

    if open_symbols and not req.force_with_open_positions:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "OPEN_POSITIONS_EXIST",
                "message": f"Cannot reset P&L while {len(open_symbols)} position(s) are open without force_with_open_positions=true.",
                "open_symbols": open_symbols,
            },
        )

    st = db.query(AppSettings).filter_by(id=1).first()
    active_type = st.active_account_type if st else "DEMO"
    now = now_utc()
    current_equity = _get_live_or_profile_equity(db, active_type)

    # 2. Compute realized stats for the outgoing epoch
    kpis = compute_epoch_kpis(db, account_type=active_type, scope="current")
    archived_net_pnl = Decimal(str(round(kpis["net_pnl"], 2)))
    archived_trades_count = int(kpis["total_trades"])
    archived_win_rate = Decimal(str(round(kpis["win_rate_pct"], 2)))

    # 3. Close active PnlEpoch row(s)
    active_epochs = (
        db.query(PnlEpoch)
        .filter(PnlEpoch.ended_at_utc.is_(None))
        .order_by(PnlEpoch.id.asc())
        .all()
    )
    for ep in active_epochs:
        ep.ended_at_utc = now
        ep.ending_equity_usd = Decimal(str(current_equity))
        ep.archived_net_pnl = archived_net_pnl
        ep.archived_trades_count = archived_trades_count
        ep.archived_win_rate_pct = archived_win_rate

    total_epochs = db.query(PnlEpoch).count()
    new_epoch = PnlEpoch(
        epoch_label=f"Epoch {total_epochs + 1}",
        started_at_utc=now,
        ended_at_utc=None,
        starting_equity_usd=Decimal(str(current_equity)),
        ending_equity_usd=None,
        archived_net_pnl=Decimal("0.00"),
        archived_trades_count=0,
        archived_win_rate_pct=Decimal("0.00"),
        reset_reason=reason,
    )
    db.add(new_epoch)

    # 4. Update system_settings
    set_system_setting(db, "pnl_reset_timestamp_utc", now.isoformat())
    set_system_setting(db, "pnl_baseline_equity_usd", f"{current_equity:.2f}")

    # 5. Clear any active daily drawdown circuit-breaker pause flag (and record why it cleared)
    if scheduler.circuit_breaker_tripped:
        scheduler._record_circuit_breaker_event(
            db,
            title="Circuit Breaker Cleared (P&L epoch reset)",
            severity="INFO",
            details={"note": "Cleared by Reset P&L / Start Fresh", "previous_reason": scheduler.circuit_breaker_reason},
        )
    scheduler.circuit_breaker_code = None
    scheduler.circuit_breaker_tripped = False
    scheduler.circuit_breaker_until_utc = None
    scheduler.circuit_breaker_reason = None
    # [FIX] Resetting the P&L display epoch must NOT resume trading. It used to flip HALTED -> AUTO,
    # which let a kill-switch / drawdown HALT be undone with a cosmetic "Reset P&L" click (and the
    # kill switch would then re-trip, oscillating). Resuming is now an explicit execution-mode change.

    db.commit()
    db.refresh(new_epoch)

    try:
        from backend.app.api.websocket import broadcast_epoch_kpis
        await broadcast_epoch_kpis(db=db, account_type=active_type)
    except Exception as ws_err:
        logger.debug(f"WebSocket epoch KPI broadcast note: {ws_err}")

    return {
        "status": "RESET_COMPLETE",
        "epoch_id": new_epoch.id,
        "epoch_label": new_epoch.epoch_label,
        "pnl_reset_timestamp_utc": now.isoformat(),
        "pnl_reset_timestamp_ist": to_ist_str(now),
        "baseline_equity_usd": round(current_equity, 2),
        "net_pnl": 0.0,
        "total_trades": 0,
        "win_rate_pct": 0.0,
        "profit_factor": 0.0,
        "archived_epoch": {
            "net_pnl": float(archived_net_pnl),
            "trades_count": archived_trades_count,
            "win_rate_pct": float(archived_win_rate),
        },
        "circuit_breaker_cleared": True,
    }


@router.get("/pnl-epochs")
def list_pnl_epochs(db: Session = Depends(get_db)):
    """List all historical archived P&L epochs and the active current epoch."""
    epochs = db.query(PnlEpoch).order_by(PnlEpoch.id.desc()).all()
    reset_ts = get_pnl_reset_timestamp(db)
    return {
        "pnl_reset_timestamp_utc": reset_ts.isoformat() if reset_ts else None,
        "epochs": [
            {
                "id": e.id,
                "epoch_label": e.epoch_label,
                "started_at_utc": e.started_at_utc.isoformat() if e.started_at_utc else None,
                "started_at_ist": to_ist_str(e.started_at_utc) if e.started_at_utc else None,
                "ended_at_utc": e.ended_at_utc.isoformat() if e.ended_at_utc else None,
                "ended_at_ist": to_ist_str(e.ended_at_utc) if e.ended_at_utc else None,
                "starting_equity_usd": float(e.starting_equity_usd or 0),
                "ending_equity_usd": float(e.ending_equity_usd) if e.ending_equity_usd is not None else None,
                "archived_net_pnl": float(e.archived_net_pnl or 0),
                "archived_trades_count": int(e.archived_trades_count or 0),
                "archived_win_rate_pct": float(e.archived_win_rate_pct or 0),
                "reset_reason": e.reset_reason,
                "is_active": e.ended_at_utc is None,
            }
            for e in epochs
        ],
    }


@router.get("/kpis")
def get_epoch_kpis(
    scope: str = Query("current", description="current or all_time"),
    account_type: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Return dashboard KPIs (Net PnL, Win Rate, Profit Factor, Equity Curve) scoped to current epoch or all_time."""
    st = db.query(AppSettings).filter_by(id=1).first()
    active_type = (account_type or (st.active_account_type if st else "DEMO")).upper()
    kpis = compute_epoch_kpis(db, account_type=active_type, scope=scope)
    reset_ts = get_pnl_reset_timestamp(db)
    active_epoch = db.query(PnlEpoch).filter(PnlEpoch.ended_at_utc.is_(None)).order_by(PnlEpoch.id.desc()).first()
    kpis["account_type"] = active_type
    kpis["pnl_reset_timestamp_utc"] = reset_ts.isoformat() if reset_ts else None
    kpis["epoch_label"] = active_epoch.epoch_label if active_epoch else "Epoch 1"
    kpis["circuit_breaker_tripped"] = bool(scheduler.circuit_breaker_tripped)
    kpis["circuit_breaker_reason"] = scheduler.circuit_breaker_reason
    return kpis


class DivergenceCheckRequest(BaseModel):
    account_type: Optional[str] = None
    send_alert: bool = True


class RunBackupRequest(BaseModel):
    retention_count: int = 14
    label: Optional[str] = None


@router.get("/metrics")
def get_operational_metrics(
    window_hours: int = Query(24, ge=1, le=720),
    account_type: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Phase 7 Hardening: Operational metrics (orders, rejects, gate hits, alerts, RiskGovernor, LLM & backups)."""
    from backend.app.core.hardening import collect_operational_metrics

    return collect_operational_metrics(db, window_hours=window_hours, account_type=account_type)


@router.post("/divergence-check")
async def run_ledger_broker_divergence_check(
    payload: Optional[DivergenceCheckRequest] = None,
    db: Session = Depends(get_db),
):
    """Phase 7 Hardening: Compare MySQL TradeLedger OPEN positions vs live MT5 broker positions."""
    from backend.app.core.hardening import check_ledger_broker_divergence

    req = payload or DivergenceCheckRequest()
    return await check_ledger_broker_divergence(
        db,
        account_type=req.account_type,
        send_alert=req.send_alert,
    )


@router.get("/backups")
def get_backup_inventory():
    """Phase 7 Hardening: List verified MySQL + Parquet backup bundles."""
    from backend.app.core.backup_restore import list_backups

    backups = list_backups()
    return {"count": len(backups), "backups": backups}


@router.post("/backups/run")
def trigger_full_backup(
    payload: Optional[RunBackupRequest] = None,
    db: Session = Depends(get_db),
):
    """Phase 7 Hardening: Trigger an immediate SHA-256-verified MySQL + Parquet backup."""
    from backend.app.core.backup_restore import create_full_backup

    req = payload or RunBackupRequest()
    bind = db.get_bind()
    return create_full_backup(
        bind,
        retention_count=max(1, min(90, int(req.retention_count))),
        label=req.label,
    )
