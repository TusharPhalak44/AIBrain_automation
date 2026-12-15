"""Single Source of Truth (SSOT) Account State & Equity Resolution Service (V4 Phase 1.5).

Resolves account equity, balance, margin, and floating PnL with explicit source and age:
1. Live MT5 terminal (`mt5.account_info()`) when connected -> source="MT5_LIVE", age=0.0s.
2. Synced MySQL `MT5AccountProfile` (`last_equity`, `last_balance`, `updated_at_utc`) -> source="DB_PROFILE".
3. Otherwise -> source="UNKNOWN", equity=0.0.

INVARIANT #5: NEVER invent an account balance (zero 1000.0 / 10000.0 / 50000.0 fallbacks).
For sizing, callers use `get_sizing_equity()` which refuses unknown or stale (> max_age_sec) equity.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Optional, Tuple

from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import AppSettings, MT5AccountProfile
from backend.app.mt5_bridge.connector import mt5_connector

logger = logging.getLogger(__name__)

# Default staleness threshold for DB_PROFILE equity when explicit freshness enforcement is requested (seconds)
DEFAULT_MAX_EQUITY_AGE_SEC = 3600


@dataclass
class AccountSnapshot:
    account_type: str
    equity: float
    balance: float
    margin: float
    free_margin: float
    floating_pnl: float
    source: str  # "MT5_LIVE" | "DB_PROFILE" | "UNKNOWN"
    as_of_utc: Optional[datetime]
    age_seconds: Optional[float]
    is_stale: bool
    login: Optional[int] = None  # broker login the MT5_LIVE reading came from (None for DB/UNKNOWN)


class AccountStateService:
    """Single source of truth for reading account equity, balance, and margin."""

    def resolve_active_account_type(self, db: Optional[Session], account_type: Optional[str] = None) -> str:
        if account_type:
            return account_type.upper()
        if db is not None:
            st = db.query(AppSettings).filter_by(id=1).first()
            if st and st.active_account_type:
                return st.active_account_type.upper()
        return "DEMO"

    def get_account_state(
        self,
        db: Optional[Session],
        account_type: Optional[str] = None,
        max_age_sec: Optional[float] = None,
        now_dt: Optional[datetime] = None,
    ) -> AccountSnapshot:
        """Return live MT5 account state if connected, else synced DB profile, else UNKNOWN (0.0)."""
        now = now_dt or now_utc()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        acc_type = self.resolve_active_account_type(db, account_type)

        # 1. Prefer live MT5 broker account_info when connected (strictly via mt5_actor)
        if mt5_connector.is_connected:
            try:
                from backend.app.mt5_bridge.mt5_actor import mt5_actor

                def _read_acct():
                    import MetaTrader5 as mt5
                    return mt5.account_info()

                acct = mt5_actor.execute_sync(_read_acct)
                if acct is not None:
                    eq = float(getattr(acct, "equity", 0.0) or 0.0)
                    bal = float(getattr(acct, "balance", 0.0) or 0.0)
                    margin = float(getattr(acct, "margin", 0.0) or 0.0)
                    free_m = float(getattr(acct, "margin_free", max(0.0, eq - margin)) or 0.0)
                    profit = float(getattr(acct, "profit", eq - bal) or 0.0)
                    if eq > 0:
                        return AccountSnapshot(
                            account_type=acc_type,
                            equity=round(eq, 2),
                            balance=round(bal, 2),
                            margin=round(margin, 2),
                            free_margin=round(free_m, 2),
                            floating_pnl=round(profit, 2),
                            source="MT5_LIVE",
                            as_of_utc=now,
                            age_seconds=0.0,
                            is_stale=False,
                            login=int(getattr(acct, "login", 0) or 0) or None,
                        )
            except Exception as exc:
                logger.debug(f"AccountState MT5 live read note: {exc}")

        # 2. Fallback to synced MT5AccountProfile in MySQL
        if db is not None:
            profile = db.query(MT5AccountProfile).filter_by(account_type=acc_type).first()
            if profile and profile.last_equity is not None and float(profile.last_equity) > 0:
                eq = float(profile.last_equity)
                bal = (
                    float(profile.last_balance)
                    if (profile.last_balance is not None and float(profile.last_balance) > 0)
                    else eq
                )
                updated = profile.updated_at_utc
                age_sec: Optional[float] = None
                if updated is not None:
                    if updated.tzinfo is None:
                        updated = updated.replace(tzinfo=timezone.utc)
                    age_sec = max(0.0, (now - updated).total_seconds())
                stale = bool(
                    max_age_sec is not None
                    and age_sec is not None
                    and age_sec > float(max_age_sec)
                )
                return AccountSnapshot(
                    account_type=acc_type,
                    equity=round(eq, 2),
                    balance=round(bal, 2),
                    margin=0.0,
                    free_margin=round(eq, 2),
                    floating_pnl=round(eq - bal, 2),
                    source="DB_PROFILE",
                    as_of_utc=updated,
                    age_seconds=round(age_sec, 2) if age_sec is not None else None,
                    is_stale=stale,
                )

        # 3. Unknown — NEVER invent a balance
        return AccountSnapshot(
            account_type=acc_type,
            equity=0.0,
            balance=0.0,
            margin=0.0,
            free_margin=0.0,
            floating_pnl=0.0,
            source="UNKNOWN",
            as_of_utc=None,
            age_seconds=None,
            is_stale=True,
        )

    def get_sizing_equity(
        self,
        db: Optional[Session],
        account_type: Optional[str] = None,
        max_age_sec: Optional[float] = None,
        now_dt: Optional[datetime] = None,
    ) -> Tuple[bool, float, AccountSnapshot, str]:
        """Return (ok, equity, snapshot, reason) for trade sizing; refuses unknown or stale equity."""
        snap = self.get_account_state(db=db, account_type=account_type, max_age_sec=max_age_sec, now_dt=now_dt)
        if snap.equity <= 0 or snap.source == "UNKNOWN":
            return (
                False,
                0.0,
                snap,
                "Account equity unknown (no live MT5 equity and no synced profile equity); refusing to size a trade.",
            )
        if snap.is_stale:
            return (
                False,
                0.0,
                snap,
                f"Account equity from {snap.source} is stale ({snap.age_seconds:.0f}s > {max_age_sec}s limit); refusing to size a trade.",
            )
        return True, snap.equity, snap, "OK"


account_state_service = AccountStateService()
