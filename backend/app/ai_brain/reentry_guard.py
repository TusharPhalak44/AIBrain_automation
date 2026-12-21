"""Re-entry guard: stops the system from re-taking a trade idea the market has just rejected.

1. After a losing trade, the same symbol + direction stays blocked until H1 prints a *fresh* break of structure in that
   direction (or REENTRY_MAX_BLOCK_HOURS pass).
2. A symbol that has lost MAX_LOSSES_PER_SYMBOL_PER_DAY times since broker midnight is done for the day.

The rule itself is pure (`evaluate_reentry`) so live gates and PIPELINE_REPLAY share it.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Optional, Tuple

from sqlalchemy.orm import Session

from backend.app.core.clock_sync import get_broker_midnight_utc
from backend.app.db.models import AppSettings, TradeLedger

MAX_LOSSES_PER_SYMBOL_PER_DAY = 2
REENTRY_MAX_BLOCK_HOURS = 24


def _utc(val: Any) -> Optional[datetime]:
    if val is None:
        return None
    dt = val if isinstance(val, datetime) else datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def evaluate_reentry(
    losses: Iterable[Tuple[str, datetime]],
    direction: str,
    h1_structure: Optional[Dict[str, Any]],
    now: datetime,
) -> Tuple[bool, str]:
    """`losses` = (direction, closed_at_utc) of losing trades on this symbol.

    Without `h1_structure` (callers that do not trade H1 structure) only the daily loss cap applies.
    """
    now_u = _utc(now)
    rows = [(str(d).upper(), _utc(t)) for d, t in losses if t is not None]
    rows = [(d, t) for d, t in rows if t <= now_u]

    midnight = get_broker_midnight_utc(now_u)
    today = sum(1 for _, t in rows if t >= midnight)
    if today >= MAX_LOSSES_PER_SYMBOL_PER_DAY:
        return False, f"REENTRY_DAILY_LOSS_CAP: {today} losing trades on this pair today (max {MAX_LOSSES_PER_SYMBOL_PER_DAY})."

    if h1_structure is None:
        return True, "OK"
    dir_u = (direction or "").upper()
    same = [t for d, t in rows if d == dir_u and now_u - t < timedelta(hours=REENTRY_MAX_BLOCK_HOURS)]
    if same:
        last_loss = max(same)
        bos = _utc(h1_structure.get("last_bull_bos_utc" if dir_u == "BUY" else "last_bear_bos_utc"))
        if bos is None or bos <= last_loss:
            return False, (
                f"REENTRY_NEEDS_FRESH_BOS: last {dir_u} lost at {last_loss:%Y-%m-%d %H:%M} UTC and H1 has not broken "
                f"structure in that direction since."
            )
    return True, "OK"


def check_reentry_guard(
    db: Session,
    symbol: str,
    direction: str,
    h1_structure: Optional[Dict[str, Any]],
    now: datetime,
) -> Tuple[bool, str]:
    """Live wrapper around `evaluate_reentry` using the active account's TradeLedger."""
    now_u = _utc(now)
    base = symbol.rstrip("#").upper()
    st = db.query(AppSettings).filter_by(id=1).first()
    account = (st.active_account_type if st and st.active_account_type else "DEMO").upper()
    rows = (
        db.query(TradeLedger.symbol, TradeLedger.direction, TradeLedger.closed_at_utc)
        .filter(
            TradeLedger.status == "CLOSED",
            TradeLedger.account_type == account,
            TradeLedger.net_pnl < 0,
            TradeLedger.closed_at_utc >= now_u - timedelta(hours=max(48, REENTRY_MAX_BLOCK_HOURS)),
        )
        .all()
    )
    return evaluate_reentry(
        [(d, t) for s, d, t in rows if (s or "").rstrip("#").upper() == base], direction, h1_structure, now_u
    )
