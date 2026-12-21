"""Non-Destructive P&L Epoch & System Settings Helpers."""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import SystemSetting, TradeLedger, PnlEpoch


def get_system_setting(db: Session, key: str, default: Optional[str] = None) -> Optional[str]:
    """Fetch a string value from system_settings."""
    row = db.query(SystemSetting).filter_by(key=key).first()
    return row.value if (row and row.value is not None) else default


def set_system_setting(db: Session, key: str, value: str) -> SystemSetting:
    """Upsert a key-value pair in system_settings."""
    row = db.query(SystemSetting).filter_by(key=key).first()
    if row:
        row.value = value
        row.updated_at_utc = now_utc()
    else:
        row = SystemSetting(key=key, value=value, updated_at_utc=now_utc())
        db.add(row)
    return row


def get_pnl_reset_timestamp(db: Session) -> Optional[datetime]:
    """Parse pnl_reset_timestamp_utc from system_settings as a timezone-aware UTC datetime."""
    raw = get_system_setting(db, "pnl_reset_timestamp_utc")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def get_pnl_baseline_equity(db: Session) -> float:
    """Return pnl_baseline_equity_usd as float."""
    raw = get_system_setting(db, "pnl_baseline_equity_usd", "0.00")
    try:
        return float(raw or 0.0)
    except Exception:
        return 0.0


def epoch_trade_filter(reset_ts: datetime):
    """Rows of the current epoch: still-active trades, trades closed in it, and other rows opened in it."""
    active = TradeLedger.status.in_(["OPEN", "PARTIAL_TP1", "PENDING", "PLANNED", "SUBMITTING"])
    closed_in_epoch = (TradeLedger.status == "CLOSED") & (TradeLedger.closed_at_utc >= reset_ts)
    opened_in_epoch = (TradeLedger.status != "CLOSED") & (TradeLedger.opened_at_utc >= reset_ts)
    return active | closed_in_epoch | opened_in_epoch


def filter_closed_trades_by_epoch(
    db: Session,
    account_type: Optional[str] = None,
    scope: str = "current",
) -> List[TradeLedger]:
    """
    Query CLOSED trades from TradeLedger, scoped to the active P&L epoch by default
    (closed_at_utc >= pnl_reset_timestamp_utc), or all_time when scope == 'all_time'.
    """
    query = db.query(TradeLedger).filter(TradeLedger.status == "CLOSED")
    if account_type:
        query = query.filter(TradeLedger.account_type == account_type.upper())
    else:
        # Exclude PAPER simulation trades from aggregate live/demo PnL
        query = query.filter(TradeLedger.account_type != "PAPER")

    if scope.lower() != "all_time":
        reset_ts = get_pnl_reset_timestamp(db)
        if reset_ts is not None:
            query = query.filter(TradeLedger.closed_at_utc.isnot(None))
            query = query.filter(TradeLedger.closed_at_utc >= reset_ts)

    return query.order_by(TradeLedger.closed_at_utc.asc()).all()


def compute_epoch_kpis(
    db: Session,
    account_type: Optional[str] = None,
    scope: str = "current",
) -> Dict[str, Any]:
    """Compute Net PnL, Gross PnL, Fees, Win Rate %, Profit Factor, and Equity Curve."""
    trades = filter_closed_trades_by_epoch(db, account_type=account_type, scope=scope)
    total = len(trades)
    wins = sum(1 for t in trades if float(t.net_pnl or 0.0) > 0.0)
    losses = sum(1 for t in trades if float(t.net_pnl or 0.0) < 0.0)
    net_pnl = sum(float(t.net_pnl or 0.0) for t in trades)
    gross_pnl = sum(float(t.gross_pnl or 0.0) for t in trades)
    fees_drag = sum(float(t.commission or 0.0) + float(t.swap or 0.0) for t in trades)

    gross_profit = sum(float(t.net_pnl or 0.0) for t in trades if float(t.net_pnl or 0.0) > 0.0)
    gross_loss = sum(abs(float(t.net_pnl or 0.0)) for t in trades if float(t.net_pnl or 0.0) < 0.0)
    profit_factor = (
        round(gross_profit / gross_loss, 2)
        if gross_loss > 0
        else (round(gross_profit, 2) if gross_profit > 0 else 0.0)
    )
    win_rate_pct = round((wins / total) * 100.0, 2) if total > 0 else 0.0

    baseline_eq = get_pnl_baseline_equity(db)
    cum = 0.0
    equity_curve = []
    for t in trades:
        cum += float(t.net_pnl or 0.0)
        equity_curve.append({
            "trade_id": t.id,
            "symbol": t.symbol,
            "closed_at_utc": t.closed_at_utc.isoformat() if t.closed_at_utc else None,
            "net_pnl": round(float(t.net_pnl or 0.0), 2),
            "cumulative_pnl": round(cum, 2),
            "equity": round(baseline_eq + cum, 2),
        })

    return {
        "scope": scope,
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate_pct,
        "profit_factor": profit_factor,
        "net_pnl": round(net_pnl, 2),
        "gross_pnl": round(gross_pnl, 2),
        "fees_drag": round(fees_drag, 2),
        "baseline_equity_usd": round(baseline_eq, 2),
        "equity_curve": equity_curve,
    }
