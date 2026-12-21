"""Single-Authority Risk Management Governor (AIBrain V5 Module E / Phase 1).

Replaces the three overlapping drawdown checks (EA 2.5%, kill switch realised %,
breaker 3%) with ONE persisted, broker-midnight-anchored RiskGovernor that every
order path (AUTO, COPILOT, MANUAL, M1 plan dispatch) consults before order_send.

Default limits (all configurable via AppSettings):
  - Risk per trade:           0.25-0.50% (LIVE_SMALL stage: 0.10%)
  - Max $ risk per trade:     configurable (default $50)
  - Total open risk:          2.0% of equity (+ USD/R portfolio caps)
  - Daily loss (real+float):  2.0% vs persisted broker 00:00 baseline -> HALT entries until next broker day
  - Weekly loss:              4.0% vs persisted broker Monday 00:00 baseline -> HALT until Monday + operator ack
  - Monthly / peak-to-trough: 8.0% vs persisted peak equity HWM -> HALTED + operator review
  - Consecutive losses:       4 -> Pause 4h
  - Margin usage:             15.0% -> Reject new
  - Per-currency net exposure: +/-2 positions -> Reject new
  - Correlated cluster:       rolling corr > 0.80 -> 1 position per direction
  - Per-combination loss:     2x expected MC max DD -> Auto-move to PROBATION

Hard safety invariant:
  - Adaptive learning multipliers are strictly clamped to [0.0, 1.0].
    Nothing automated may raise risk %, lot caps, or DD limits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple
import pandas as pd
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from backend.app.ai_brain.portfolio_risk import (
    check_portfolio_overlap,
    compute_open_portfolio_risk,
)
from backend.app.core.account_state import AccountSnapshot, account_state_service
from backend.app.core.clock_sync import (
    get_broker_midnight_utc,
    get_broker_time,
    now_utc,
)
from backend.app.core.risk_engine import risk_engine
from backend.app.db.models import (
    AppSettings,
    RiskGovernorState,
    SystemHealthEvent,
    TradeLedger,
)
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.mt5_bridge.mt5_actor import mt5_actor

logger = logging.getLogger(__name__)

# Section 7 defaults (used when AppSettings row or specific column is absent)
DEFAULT_DAILY_DD_PCT = 2.0
DEFAULT_WEEKLY_DD_PCT = 4.0
DEFAULT_MONTHLY_DD_PCT = 8.0
DEFAULT_MAX_OPEN_RISK_PCT = 2.0
DEFAULT_MAX_MARGIN_PCT = 15.0
DEFAULT_CONSEC_LOSS_LIMIT = 4
DEFAULT_CONSEC_LOSS_PAUSE_HOURS = 4
DEFAULT_MAX_NET_CCY_EXPOSURE = 2
DEFAULT_CORR_THRESHOLD = 0.80
DEFAULT_LIVE_SMALL_RISK_PCT = 0.10
DEFAULT_EA_BACKSTOP_EXTRA_PCT = 1.0
# Hard per-trade / daily-DD ceilings (SSOT). AppSettings + UI may only go at or below these.
HARD_MAX_SCALP_RISK_PCT = 0.50
HARD_MAX_SWING_RISK_PCT = 1.00
HARD_MAX_DAILY_DD_LIMIT_PCT = 2.0
DEFAULT_SCALP_RISK_PCT = HARD_MAX_SCALP_RISK_PCT
DEFAULT_SWING_RISK_PCT = HARD_MAX_SWING_RISK_PCT
# An equity-derived drawdown breach must be seen on this many consecutive checks before an auto-HALT.
DD_BREACH_CONFIRMATIONS = 2


def style_risk_ceiling(mode: str, st: Optional[AppSettings] = None) -> float:
    """SSOT per-trade risk % ceiling for SCALP/SWING (AppSettings capped by hard max)."""
    mode_u = str(mode or "SCALP").upper()
    hard = HARD_MAX_SWING_RISK_PCT if mode_u == "SWING" else HARD_MAX_SCALP_RISK_PCT
    default = DEFAULT_SWING_RISK_PCT if mode_u == "SWING" else DEFAULT_SCALP_RISK_PCT
    if st is None:
        return float(hard)
    raw = getattr(st, "swing_risk_pct" if mode_u == "SWING" else "scalp_risk_pct", None)
    try:
        configured = float(raw) if raw is not None else float(default)
    except (TypeError, ValueError):
        configured = float(default)
    if configured <= 0:
        configured = float(default)
    return round(min(configured, hard), 4)


def resolve_trade_risk_pct(
    mode: str,
    *,
    st: Optional[AppSettings] = None,
    pair_risk_pct: Optional[float] = None,
    risk_pct_override: Optional[float] = None,
) -> float:
    """Single sizing resolver: min(pair, AppSettings style ceiling, hard max, optional override)."""
    ceiling = style_risk_ceiling(mode, st)
    risk = ceiling
    if pair_risk_pct is not None:
        try:
            pair_val = float(pair_risk_pct)
        except (TypeError, ValueError):
            pair_val = ceiling
        if pair_val > 0:
            risk = min(ceiling, pair_val)
    if risk_pct_override is not None:
        try:
            ov = float(risk_pct_override)
        except (TypeError, ValueError):
            ov = 0.0
        if ov > 0:
            risk = min(risk, ov) if risk > 0 else ov
    return round(max(0.0, min(risk, ceiling)), 4)


def validate_risk_lock_caps(
    *,
    scalp_risk_pct: Optional[float] = None,
    swing_risk_pct: Optional[float] = None,
    daily_dd_limit_pct: Optional[float] = None,
) -> Optional[str]:
    """Return an error message if a UI/API risk lock exceeds the hard ceiling; else None."""
    if scalp_risk_pct is not None and float(scalp_risk_pct) > HARD_MAX_SCALP_RISK_PCT + 1e-9:
        return (
            f"scalp_risk_pct {float(scalp_risk_pct):.2f}% exceeds hard max "
            f"{HARD_MAX_SCALP_RISK_PCT:.2f}% (per-trade ceiling)."
        )
    if swing_risk_pct is not None and float(swing_risk_pct) > HARD_MAX_SWING_RISK_PCT + 1e-9:
        return (
            f"swing_risk_pct {float(swing_risk_pct):.2f}% exceeds hard max "
            f"{HARD_MAX_SWING_RISK_PCT:.2f}% (per-trade ceiling)."
        )
    if daily_dd_limit_pct is not None and float(daily_dd_limit_pct) > HARD_MAX_DAILY_DD_LIMIT_PCT + 1e-9:
        return (
            f"daily_dd_limit_pct {float(daily_dd_limit_pct):.2f}% exceeds hard max "
            f"{HARD_MAX_DAILY_DD_LIMIT_PCT:.2f}%."
        )
    return None


def clamp_adaptive_risk_multiplier(multiplier: float) -> float:
    """Strictly clamp automated risk multiplier to [0.0, 1.0]. Learning may ONLY reduce risk."""
    try:
        val = float(multiplier)
    except (TypeError, ValueError):
        return 0.0
    if val != val:  # NaN guard
        return 0.0
    return round(max(0.0, min(1.0, val)), 4)


def get_broker_week_start_utc(
    reference_utc: Optional[datetime] = None,
    offset_sec: Optional[int] = None,
) -> datetime:
    """Return UTC timestamp of Monday 00:00:00 in broker server time."""
    dt = reference_utc or now_utc()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    daily_mid = get_broker_midnight_utc(dt, offset_sec=offset_sec)
    broker_dt = get_broker_time(dt, offset_sec=offset_sec)
    # Monday = 0 ... Sunday = 6
    days_since_monday = broker_dt.weekday()
    return daily_mid - timedelta(days=days_since_monday)


@dataclass
class RiskGovernorConfig:
    daily_dd_limit_pct: float = DEFAULT_DAILY_DD_PCT
    weekly_dd_limit_pct: float = DEFAULT_WEEKLY_DD_PCT
    monthly_dd_limit_pct: float = DEFAULT_MONTHLY_DD_PCT
    max_total_open_risk_pct: float = DEFAULT_MAX_OPEN_RISK_PCT
    max_total_open_risk_usd: float = 250.0
    max_total_open_risk_r: float = 5.0
    max_margin_usage_pct: float = DEFAULT_MAX_MARGIN_PCT
    max_dollar_risk_per_trade: float = 50.0
    max_consecutive_losses: int = DEFAULT_CONSEC_LOSS_LIMIT
    consecutive_loss_pause_hours: int = DEFAULT_CONSEC_LOSS_PAUSE_HOURS
    max_net_currency_exposure: int = DEFAULT_MAX_NET_CCY_EXPOSURE
    correlation_threshold: float = DEFAULT_CORR_THRESHOLD
    live_small_risk_pct: float = DEFAULT_LIVE_SMALL_RISK_PCT
    mt5_disconnect_sec: int = 120
    broker_tz_offset_sec: int = 7200

    @classmethod
    def from_settings(cls, st: Optional[AppSettings]) -> "RiskGovernorConfig":
        if st is None:
            return cls()
        return cls(
            daily_dd_limit_pct=float(getattr(st, "daily_dd_limit_pct", DEFAULT_DAILY_DD_PCT) or DEFAULT_DAILY_DD_PCT),
            weekly_dd_limit_pct=float(getattr(st, "weekly_dd_limit_pct", DEFAULT_WEEKLY_DD_PCT) or DEFAULT_WEEKLY_DD_PCT),
            monthly_dd_limit_pct=float(getattr(st, "monthly_dd_limit_pct", DEFAULT_MONTHLY_DD_PCT) or DEFAULT_MONTHLY_DD_PCT),
            max_total_open_risk_pct=float(getattr(st, "max_total_open_risk_pct", DEFAULT_MAX_OPEN_RISK_PCT) or DEFAULT_MAX_OPEN_RISK_PCT),
            max_total_open_risk_usd=float(getattr(st, "max_total_open_risk_usd", 250.0) or 250.0),
            max_total_open_risk_r=float(getattr(st, "max_total_open_risk_r", 5.0) or 5.0),
            max_margin_usage_pct=float(getattr(st, "max_margin_usage_pct", DEFAULT_MAX_MARGIN_PCT) or DEFAULT_MAX_MARGIN_PCT),
            max_dollar_risk_per_trade=float(getattr(st, "max_dollar_risk_per_trade", 50.0) or 50.0),
            max_consecutive_losses=int(getattr(st, "kill_switch_max_consecutive_losses", DEFAULT_CONSEC_LOSS_LIMIT) or DEFAULT_CONSEC_LOSS_LIMIT),
            consecutive_loss_pause_hours=int(getattr(st, "consecutive_loss_pause_hours", DEFAULT_CONSEC_LOSS_PAUSE_HOURS) or DEFAULT_CONSEC_LOSS_PAUSE_HOURS),
            max_net_currency_exposure=int(getattr(st, "max_net_currency_exposure", DEFAULT_MAX_NET_CCY_EXPOSURE) or DEFAULT_MAX_NET_CCY_EXPOSURE),
            live_small_risk_pct=float(getattr(st, "live_small_risk_pct", DEFAULT_LIVE_SMALL_RISK_PCT) or DEFAULT_LIVE_SMALL_RISK_PCT),
            mt5_disconnect_sec=int(getattr(st, "kill_switch_mt5_disconnect_sec", 120) or 120),
            broker_tz_offset_sec=int(getattr(st, "broker_tz_offset_sec", 7200) or 7200),
        )


@dataclass
class RiskDecision:
    allowed: bool
    action: str  # OK, SIZE_DOWN, REJECT, HALT_DAILY, HALT_WEEKLY, HALTED_MONTHLY, PAUSE_CONSEC_LOSS, PROBATION_COMBO
    code: str
    reason: str
    effective_risk_pct: float = 0.0
    effective_max_dollar_risk: float = 0.0
    metrics: Dict[str, Any] = field(default_factory=dict)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class RiskGovernor:
    """Single source of truth for portfolio, drawdown, margin, and kill-switch enforcement."""

    def __init__(self) -> None:
        self._mt5_disconnect_since_utc: Optional[datetime] = None
        # Consecutive observations of the same equity-derived drawdown breach (key -> count).
        self._dd_breach_streak: Dict[str, int] = {}
        self._last_unreliable_log_utc: Optional[datetime] = None

    def assess_equity_reliability(self, db: Session, snap: AccountSnapshot) -> Tuple[bool, str]:
        """Return (reliable, reason) for an equity reading used by drawdown kill switches / breakers.

        A drawdown halt must never be raised from a glitched reading: only a fresh, non-zero
        MT5_LIVE snapshot whose broker login matches the configured profile counts.
        """
        if snap is None:
            return False, "NO_SNAPSHOT"
        if float(snap.equity or 0.0) <= 0:
            return False, "ZERO_EQUITY"
        if str(snap.source or "").upper() != "MT5_LIVE":
            return False, f"SOURCE_{str(snap.source or 'UNKNOWN').upper()}"
        if bool(snap.is_stale):
            return False, "STALE_SNAPSHOT"
        snap_login = getattr(snap, "login", None)
        if snap_login:
            try:
                from backend.app.db.models import MT5AccountProfile

                prof = db.query(MT5AccountProfile).filter_by(account_type=(snap.account_type or "DEMO").upper()).first()
                expected = int(prof.login_id) if (prof is not None and prof.login_id) else None
                if expected and int(snap_login) != expected:
                    return False, f"LOGIN_MISMATCH (terminal {snap_login} != profile {expected})"
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug(f"Equity reliability login check note: {exc}")
        return True, "OK"

    def confirm_breach(self, key: str, breached: bool, required: int = DD_BREACH_CONFIRMATIONS) -> bool:
        """Track consecutive equity-derived breach observations; True once `required` in a row are seen."""
        if not breached:
            self._dd_breach_streak.pop(key, None)
            return False
        n = self._dd_breach_streak.get(key, 0) + 1
        self._dd_breach_streak[key] = n
        return n >= max(1, int(required))

    def reset_breach_streaks(self, prefix: Optional[str] = None) -> None:
        if prefix is None:
            self._dd_breach_streak = {}
        else:
            self._dd_breach_streak = {k: v for k, v in self._dd_breach_streak.items() if not k.startswith(prefix)}

    def _read_live_floating_pnl(self) -> float:
        """Read live MT5 floating PnL strictly via mt5_actor."""
        if not mt5_connector.is_connected:
            return 0.0
        try:
            def _fetch_float() -> float:
                import MetaTrader5 as mt5
                pos = mt5.positions_get()
                if not pos:
                    return 0.0
                return float(sum(float(getattr(p, "profit", 0.0) or 0.0) + float(getattr(p, "swap", 0.0) or 0.0) for p in pos))

            return float(mt5_actor.execute_sync(_fetch_float))
        except Exception:
            return 0.0

    def _get_or_create_state(
        self,
        db: Session,
        account_type: str,
        current_equity: float,
        cfg: RiskGovernorConfig,
        now: datetime,
    ) -> RiskGovernorState:
        """Load persisted baselines for `account_type`, rolling daily/weekly anchors at broker 00:00."""
        acc = (account_type or "DEMO").upper()
        state = db.query(RiskGovernorState).filter_by(account_type=acc).first()
        daily_anchor = get_broker_midnight_utc(now, offset_sec=cfg.broker_tz_offset_sec)
        weekly_anchor = get_broker_week_start_utc(now, offset_sec=cfg.broker_tz_offset_sec)

        if state is None:
            eq_dec = Decimal(str(round(max(0.0, current_equity), 2)))
            state = RiskGovernorState(
                account_type=acc,
                daily_anchor_utc=daily_anchor,
                daily_baseline_equity=eq_dec,
                weekly_anchor_utc=weekly_anchor,
                weekly_baseline_equity=eq_dec,
                peak_equity=eq_dec,
            )
            db.add(state)
            db.flush()
            return state

        changes = self._baseline_changes(state, current_equity, daily_anchor, weekly_anchor, now)
        if changes:
            changes = self._persist_baselines(db, acc, current_equity, daily_anchor, weekly_anchor, now) or changes
            for name, value in changes.items():
                set_committed_value(state, name, value)
        return state

    @staticmethod
    def _baseline_changes(
        state: RiskGovernorState,
        current_equity: float,
        daily_anchor: datetime,
        weekly_anchor: datetime,
        now: datetime,
    ) -> Dict[str, Any]:
        """Baseline/anchor/peak values that `current_equity` at `now` would change on `state`."""
        changes: Dict[str, Any] = {}
        equity = Decimal(str(round(current_equity, 2)))
        cur_daily_anchor = _as_utc(state.daily_anchor_utc)
        if cur_daily_anchor is None or cur_daily_anchor < daily_anchor:
            changes["daily_anchor_utc"] = daily_anchor
            if current_equity > 0:
                changes["daily_baseline_equity"] = equity
            # Clear previous day's daily halt when new broker day begins
            if state.daily_halt_until_utc is not None and _as_utc(state.daily_halt_until_utc) <= now:
                changes["daily_halt_until_utc"] = None
        elif float(state.daily_baseline_equity or 0.0) <= 0 and current_equity > 0:
            changes["daily_baseline_equity"] = equity

        cur_weekly_anchor = _as_utc(state.weekly_anchor_utc)
        if cur_weekly_anchor is None or cur_weekly_anchor < weekly_anchor:
            changes["weekly_anchor_utc"] = weekly_anchor
            if current_equity > 0:
                changes["weekly_baseline_equity"] = equity
        elif float(state.weekly_baseline_equity or 0.0) <= 0 and current_equity > 0:
            changes["weekly_baseline_equity"] = equity

        if current_equity > float(state.peak_equity or 0.0):
            changes["peak_equity"] = equity
        return changes

    def _persist_baselines(
        self,
        db: Session,
        account_type: str,
        current_equity: float,
        daily_anchor: datetime,
        weekly_anchor: datetime,
        now: datetime,
    ) -> Optional[Dict[str, Any]]:
        """
        Write baseline changes in their own short transaction and return the stored values.

        The caller's session may stay open across awaits (MT5, Gemini). A row lock held there made the next
        synchronous check wait 50 s and froze the whole event loop, stop management included. NOWAIT keeps this
        write from ever blocking; if the row is busy, the next check (about 1 s later) writes it.
        """
        fields = (
            "daily_anchor_utc", "daily_baseline_equity", "daily_halt_until_utc",
            "weekly_anchor_utc", "weekly_baseline_equity", "peak_equity",
        )
        with Session(bind=db.get_bind()) as own:
            try:
                row = (
                    own.query(RiskGovernorState)
                    .filter_by(account_type=account_type)
                    .with_for_update(nowait=True)
                    .first()
                )
                if row is None:
                    return None
                for name, value in self._baseline_changes(row, current_equity, daily_anchor, weekly_anchor, now).items():
                    setattr(row, name, value)
                stored = {name: getattr(row, name) for name in fields}
                own.commit()
                return stored
            except OperationalError as e:
                own.rollback()
                logger.debug(f"[RISK GOVERNOR] Baseline row busy, retrying on the next check: {e.orig}")
                return None

    def sync_baselines(
        self,
        db: Session,
        account_type: Optional[str] = None,
        current_equity: Optional[float] = None,
        now_dt: Optional[datetime] = None,
        commit: bool = True,
    ) -> RiskGovernorState:
        """Persist broker-midnight daily, weekly Monday, and peak equity baselines."""
        now = _as_utc(now_dt) or now_utc()
        st = db.query(AppSettings).filter_by(id=1).first()
        cfg = RiskGovernorConfig.from_settings(st)
        acc = (account_type or (st.active_account_type if st else "DEMO") or "DEMO").upper()
        if current_equity is None:
            snap = account_state_service.get_account_state(db=db, account_type=acc, now_dt=now)
            current_equity = snap.equity
        state = self._get_or_create_state(db, acc, float(current_equity or 0.0), cfg, now)
        if commit:
            db.commit()
        return state

    def _compute_drawdown_metrics(
        self,
        db: Session,
        account_type: str,
        snap: AccountSnapshot,
        state: RiskGovernorState,
        cfg: RiskGovernorConfig,
        now: datetime,
        floating_pnl_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Compute daily, weekly, and peak-to-trough drawdown percentages and consecutive losses."""
        acc = account_type.upper()
        daily_anchor = _as_utc(state.daily_anchor_utc) or get_broker_midnight_utc(now, offset_sec=cfg.broker_tz_offset_sec)
        weekly_anchor = _as_utc(state.weekly_anchor_utc) or get_broker_week_start_utc(now, offset_sec=cfg.broker_tz_offset_sec)

        # Trades closed since broker 00:00 (STRICTLY filtered to active account, excluding PAPER)
        today_closed = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.status == "CLOSED",
                TradeLedger.account_type == acc,
                TradeLedger.closed_at_utc >= daily_anchor,
                TradeLedger.closed_at_utc <= now,
            )
            .order_by(TradeLedger.closed_at_utc.desc())
            .all()
        )
        week_closed = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.status == "CLOSED",
                TradeLedger.account_type == acc,
                TradeLedger.closed_at_utc >= weekly_anchor,
                TradeLedger.closed_at_utc <= now,
            )
            .order_by(TradeLedger.closed_at_utc.desc())
            .all()
        )

        realized_today = sum(float(t.net_pnl or 0.0) for t in today_closed)
        realized_week = sum(float(t.net_pnl or 0.0) for t in week_closed)
        floating_pnl = (
            float(floating_pnl_override)
            if floating_pnl_override is not None
            else (
                self._read_live_floating_pnl()
                if mt5_connector.is_connected
                else (float(snap.floating_pnl or 0.0) if snap.source == "MT5_LIVE" else 0.0)
            )
        )

        cur_eq = float(snap.equity or 0.0)
        daily_base = float(state.daily_baseline_equity or 0.0) or cur_eq
        weekly_base = float(state.weekly_baseline_equity or 0.0) or cur_eq
        peak_eq = max(float(state.peak_equity or 0.0), cur_eq, daily_base, weekly_base)

        # Use the more conservative (larger loss) between equity-vs-baseline AND ledger-realized+floating
        # so both live broker equity drops and DB-recorded closed losses are caught cleanly.
        daily_dd_eq = ((daily_base - cur_eq) / daily_base * 100.0) if (daily_base > 0 and cur_eq > 0 and cur_eq < daily_base) else 0.0
        net_today = realized_today + floating_pnl
        daily_dd_pnl = ((-net_today) / daily_base * 100.0) if (daily_base > 0 and net_today < 0) else 0.0
        daily_dd_pct = round(max(daily_dd_eq, daily_dd_pnl), 4)

        weekly_dd_eq = ((weekly_base - cur_eq) / weekly_base * 100.0) if (weekly_base > 0 and cur_eq > 0 and cur_eq < weekly_base) else 0.0
        net_week = realized_week + floating_pnl
        weekly_dd_pnl = ((-net_week) / weekly_base * 100.0) if (weekly_base > 0 and net_week < 0) else 0.0
        weekly_dd_pct = round(max(weekly_dd_eq, weekly_dd_pnl), 4)

        peak_dd_pct = round(((peak_eq - cur_eq) / peak_eq * 100.0), 4) if (peak_eq > 0 and cur_eq > 0 and cur_eq < peak_eq) else 0.0

        # Consecutive closed losses (most recent closed trades on this account)
        recent_closed = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.status == "CLOSED",
                TradeLedger.account_type == acc,
                TradeLedger.closed_at_utc <= now,
            )
            .order_by(TradeLedger.closed_at_utc.desc(), TradeLedger.id.desc())
            .limit(max(10, cfg.max_consecutive_losses + 2))
            .all()
        )
        # Losses closed before the operator last resumed from HALTED were already acted on
        streak_reset = _as_utc(state.loss_streak_reset_at_utc)
        if streak_reset is not None:
            recent_closed = [tr for tr in recent_closed if (_as_utc(tr.closed_at_utc) or streak_reset) > streak_reset]
        consec_losses = 0
        latest_loss_time: Optional[datetime] = None
        for tr in recent_closed:
            if float(tr.net_pnl or 0.0) < 0 or tr.exit_reason == "SL_HIT":
                consec_losses += 1
                if latest_loss_time is None:
                    latest_loss_time = _as_utc(tr.closed_at_utc)
            else:
                break

        utc_today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        sl_day_floor = min(daily_anchor, utc_today_start)
        today_consec_sl = 0
        for tr in recent_closed:
            tr_closed = _as_utc(tr.closed_at_utc)
            if tr_closed is not None and tr_closed < sl_day_floor:
                break
            if tr.exit_reason == "SL_HIT":
                today_consec_sl += 1
            else:
                break

        return {
            "account_type": acc,
            "equity": cur_eq,
            "margin": float(snap.margin or 0.0),
            "daily_anchor_utc": daily_anchor.isoformat(),
            "weekly_anchor_utc": weekly_anchor.isoformat(),
            "daily_baseline_equity": round(daily_base, 2),
            "weekly_baseline_equity": round(weekly_base, 2),
            "peak_equity": round(peak_eq, 2),
            "realized_today_usd": round(realized_today, 2),
            "realized_week_usd": round(realized_week, 2),
            "floating_pnl_usd": round(floating_pnl, 2),
            "daily_dd_pct": daily_dd_pct,
            "weekly_dd_pct": weekly_dd_pct,
            "peak_dd_pct": peak_dd_pct,
            "consecutive_losses": consec_losses,
            "today_consecutive_sl_hits": today_consec_sl,
            "latest_loss_time_utc": latest_loss_time,
        }

    def _log_critical_event(
        self,
        db: Session,
        account_type: str,
        title: str,
        details: Dict[str, Any],
        now: datetime,
    ) -> None:
        db.add(
            SystemHealthEvent(
                event_time_utc=now,
                account_type=account_type.upper(),
                component="RISK_GOVERNOR",
                severity="CRITICAL",
                title=title,
                details_json=json.dumps(details, default=str),
            )
        )

    def evaluate_pre_trade(
        self,
        db: Session,
        *,
        symbol: str,
        direction: str,
        mode: str = "SCALP",
        proposed_risk_pct: float = 0.50,
        proposed_risk_usd: Optional[float] = None,
        additional_margin: float = 0.0,
        learned_multiplier: float = 1.0,
        lifecycle_stage: Optional[str] = None,
        account_type: Optional[str] = None,
        combination_id: Optional[int] = None,
        combination_dd_r: Optional[float] = None,
        combination_expected_mc_dd_r: Optional[float] = None,
        price_dfs: Optional[Dict[str, pd.DataFrame]] = None,
        account_snapshot_override: Optional[AccountSnapshot] = None,
        floating_pnl_override: Optional[float] = None,
        now_dt: Optional[datetime] = None,
        commit_state: bool = True,
    ) -> RiskDecision:
        """Single authoritative pre-trade risk check enforcing every Section 7 limit."""
        now = _as_utc(now_dt) or now_utc()
        st = db.query(AppSettings).filter_by(id=1).first()
        cfg = RiskGovernorConfig.from_settings(st)
        acc = (account_type or (st.active_account_type if st else "DEMO") or "DEMO").upper()

        # 0. Execution mode HALTED check
        if st and (st.execution_mode or "").upper() == "HALTED":
            return RiskDecision(
                allowed=False,
                action="HALTED",
                code="MODE_HALTED",
                reason="RiskGovernor blocked order: execution_mode is HALTED.",
            )

        # 1. Reduce-only adaptive risk & LIVE_SMALL cap
        clamped_mult = clamp_adaptive_risk_multiplier(learned_multiplier)
        if clamped_mult <= 0.0:
            return RiskDecision(
                allowed=False,
                action="REJECT",
                code="ADAPTIVE_RISK_PAUSED",
                reason="RiskGovernor blocked order: adaptive risk multiplier is 0.0 (paused).",
                effective_risk_pct=0.0,
                effective_max_dollar_risk=0.0,
            )

        # Clamp proposed risk to the same AppSettings style ceiling the order executor uses.
        style_ceiling = style_risk_ceiling(mode, st)
        base_risk_pct = max(0.0, min(float(proposed_risk_pct), style_ceiling))
        sized_down = False
        if float(proposed_risk_pct) > style_ceiling + 1e-9:
            sized_down = True
        if (lifecycle_stage or "").upper() == "LIVE_SMALL":
            if base_risk_pct > cfg.live_small_risk_pct:
                base_risk_pct = cfg.live_small_risk_pct
                sized_down = True

        eff_risk_pct = round(base_risk_pct * clamped_mult, 4)
        eff_max_dollar = round(cfg.max_dollar_risk_per_trade * clamped_mult, 2)
        if clamped_mult < 1.0:
            sized_down = True

        snap = account_snapshot_override or account_state_service.get_account_state(
            db=db, account_type=acc, now_dt=now
        )
        state = self._get_or_create_state(db, acc, float(snap.equity or 0.0), cfg, now)
        metrics = self._compute_drawdown_metrics(
            db, acc, snap, state, cfg, now, floating_pnl_override=floating_pnl_override
        )
        metrics["effective_risk_pct"] = eff_risk_pct
        metrics["effective_max_dollar_risk"] = eff_max_dollar
        metrics["clamped_multiplier"] = clamped_mult

        # 2. Monthly / Peak-to-trough DD (>= 8%) -> HALTED + operator review
        if state.monthly_review_required:
            return RiskDecision(
                allowed=False,
                action="HALTED_MONTHLY",
                code="MONTHLY_DD_REVIEW_REQUIRED",
                reason=state.last_breach_reason or "Peak-to-trough drawdown limit breached; operator review required.",
                metrics=metrics,
            )
        if metrics["peak_dd_pct"] >= cfg.monthly_dd_limit_pct:
            msg = (
                f"MONTHLY_PEAK_DD_BREACH: Peak-to-trough DD {metrics['peak_dd_pct']:.2f}% "
                f">= limit {cfg.monthly_dd_limit_pct:.2f}% (peak ${metrics['peak_equity']:.2f}, equity ${metrics['equity']:.2f})."
            )
            if commit_state:
                state.monthly_review_required = True
                state.last_breach_reason = msg
                if st:
                    st.execution_mode = "HALTED"
                self._log_critical_event(db, acc, "Peak-to-Trough Drawdown HALT", {"reason": msg, **metrics}, now)
                db.commit()
            return RiskDecision(
                allowed=False,
                action="HALTED_MONTHLY",
                code="MONTHLY_DD_LIMIT",
                reason=msg,
                metrics=metrics,
            )

        # 3. Weekly loss (>= 4%) -> HALT entries until next Monday + operator ack
        if state.weekly_lock_ack_required:
            return RiskDecision(
                allowed=False,
                action="HALT_WEEKLY",
                code="WEEKLY_DD_ACK_REQUIRED",
                reason=state.last_breach_reason or "Weekly drawdown limit reached; operator acknowledgement required.",
                metrics=metrics,
            )
        weekly_lock_until = _as_utc(state.weekly_lock_until_utc)
        if weekly_lock_until and now < weekly_lock_until:
            return RiskDecision(
                allowed=False,
                action="HALT_WEEKLY",
                code="WEEKLY_DD_LOCKED",
                reason=f"Weekly drawdown lock active until {weekly_lock_until.isoformat()} (operator ack required).",
                metrics=metrics,
            )
        if metrics["weekly_dd_pct"] >= cfg.weekly_dd_limit_pct:
            next_monday = get_broker_week_start_utc(now, offset_sec=cfg.broker_tz_offset_sec) + timedelta(days=7)
            msg = (
                f"WEEKLY_DD_LIMIT: Weekly drawdown {metrics['weekly_dd_pct']:.2f}% "
                f">= limit {cfg.weekly_dd_limit_pct:.2f}%. Entries halted until Monday {next_monday.isoformat()} + operator ack."
            )
            if commit_state:
                state.weekly_lock_until_utc = next_monday
                state.weekly_lock_ack_required = True
                state.last_breach_reason = msg
                self._log_critical_event(db, acc, "Weekly Drawdown Limit Hit", {"reason": msg, **metrics}, now)
                db.commit()
            return RiskDecision(
                allowed=False,
                action="HALT_WEEKLY",
                code="WEEKLY_DD_LIMIT",
                reason=msg,
                metrics=metrics,
            )

        # 4. Daily loss (realised + floating >= 2%) -> HALT entries until next broker day
        daily_halt_until = _as_utc(state.daily_halt_until_utc)
        if daily_halt_until and now < daily_halt_until:
            return RiskDecision(
                allowed=False,
                action="HALT_DAILY",
                code="DAILY_DD_HALTED",
                reason=f"Daily drawdown halt active until {daily_halt_until.isoformat()}: {state.last_breach_reason or ''}",
                metrics=metrics,
            )
        if metrics["daily_dd_pct"] >= cfg.daily_dd_limit_pct:
            next_day = get_broker_midnight_utc(now, offset_sec=cfg.broker_tz_offset_sec) + timedelta(days=1)
            msg = (
                f"DAILY_DD_LIMIT: Daily drawdown {metrics['daily_dd_pct']:.2f}% "
                f">= limit {cfg.daily_dd_limit_pct:.2f}% (realized ${metrics['realized_today_usd']:.2f}, "
                f"floating ${metrics['floating_pnl_usd']:.2f}). Halted until next broker day {next_day.isoformat()}."
            )
            if commit_state:
                state.daily_halt_until_utc = next_day
                state.last_breach_reason = msg
                self._log_critical_event(db, acc, "Daily Drawdown Limit Hit", {"reason": msg, **metrics}, now)
                db.commit()
            return RiskDecision(
                allowed=False,
                action="HALT_DAILY",
                code="DAILY_DD_LIMIT",
                reason=msg,
                metrics=metrics,
            )

        # 5. Consecutive losses (>= 4) -> Pause 4h
        pause_until = _as_utc(state.pause_until_utc)
        if pause_until and now < pause_until:
            return RiskDecision(
                allowed=False,
                action="PAUSE_CONSEC_LOSS",
                code="CONSECUTIVE_LOSS_PAUSED",
                reason=f"Consecutive-loss pause active until {pause_until.isoformat()}: {state.pause_reason or ''}",
                metrics=metrics,
            )
        if cfg.max_consecutive_losses > 0 and metrics["consecutive_losses"] >= cfg.max_consecutive_losses:
            latest_loss = metrics.get("latest_loss_time_utc") or now
            computed_pause_until = latest_loss + timedelta(hours=cfg.consecutive_loss_pause_hours)
            if now < computed_pause_until:
                msg = (
                    f"CONSECUTIVE_LOSS_PAUSE: {metrics['consecutive_losses']} consecutive losses "
                    f"(limit {cfg.max_consecutive_losses}). Pausing entries for {cfg.consecutive_loss_pause_hours}h "
                    f"until {computed_pause_until.isoformat()}."
                )
                if commit_state:
                    state.pause_until_utc = computed_pause_until
                    state.pause_reason = msg
                    state.last_breach_reason = msg
                    db.commit()
                return RiskDecision(
                    allowed=False,
                    action="PAUSE_CONSEC_LOSS",
                    code="CONSECUTIVE_LOSS_PAUSE",
                    reason=msg,
                    metrics=metrics,
                )

        # 6. Margin usage ceiling (default 15.0%)
        if snap.equity > 0:
            margin_ok, margin_msg = risk_engine.check_margin_ceiling(
                equity=snap.equity,
                margin_used=float(snap.margin or 0.0),
                additional_required_margin=max(0.0, float(additional_margin or 0.0)),
                max_margin_pct=cfg.max_margin_usage_pct,
            )
            if not margin_ok:
                return RiskDecision(
                    allowed=False,
                    action="REJECT",
                    code="MARGIN_CEILING_BREACHED",
                    reason=margin_msg,
                    metrics=metrics,
                )

        # 7. Open positions for this account (exclude PAPER & other account!)
        open_trades = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.status.in_(["OPEN", "PARTIAL_TP1", "PENDING", "SUBMITTING"]),
                TradeLedger.account_type == acc,
            )
            .all()
        )
        est_proposed_usd = (
            float(proposed_risk_usd)
            if proposed_risk_usd is not None
            else (min(snap.equity * eff_risk_pct / 100.0, eff_max_dollar) if snap.equity > 0 else 0.0)
        )
        if eff_max_dollar > 0 and est_proposed_usd > eff_max_dollar:
            est_proposed_usd = eff_max_dollar
            sized_down = True

        open_risk = compute_open_portfolio_risk(
            open_trades,
            proposed_risk_usd=est_proposed_usd,
            proposed_risk_r=1.0,
        )
        metrics["open_risk"] = open_risk

        # Total open risk as % of equity (default 2.0%)
        if snap.equity > 0 and cfg.max_total_open_risk_pct > 0:
            projected_open_risk_pct = (open_risk["projected_risk_usd"] / snap.equity) * 100.0
            metrics["projected_open_risk_pct"] = round(projected_open_risk_pct, 3)
            if projected_open_risk_pct > cfg.max_total_open_risk_pct + 1e-6:
                return RiskDecision(
                    allowed=False,
                    action="REJECT",
                    code="TOTAL_OPEN_RISK_PCT_CAP",
                    reason=(
                        f"TOTAL_OPEN_RISK_PCT_CAP: Projected open risk {projected_open_risk_pct:.2f}% "
                        f"(${open_risk['projected_risk_usd']:.2f} / ${snap.equity:.2f}) exceeds "
                        f"limit {cfg.max_total_open_risk_pct:.2f}%."
                    ),
                    metrics=metrics,
                )

        # 8 & 9. Net FX currency exposure (+/-2) + USD/R caps + rolling correlation cluster (> 0.80)
        overlap_ok, overlap_msg, overlap_details = check_portfolio_overlap(
            symbol=symbol,
            direction=direction,
            open_trades=open_trades,
            max_net_currency_exposure=cfg.max_net_currency_exposure,
            max_total_open_risk_usd=cfg.max_total_open_risk_usd,
            max_total_open_risk_r=cfg.max_total_open_risk_r,
            proposed_risk_usd=est_proposed_usd,
            proposed_risk_r=1.0,
            price_dfs=price_dfs,
            correlation_threshold=cfg.correlation_threshold,
        )
        metrics["portfolio_overlap"] = overlap_details
        if not overlap_ok:
            code = "PORTFOLIO_OVERLAP"
            if "NET_CURRENCY_EXPOSURE" in overlap_msg:
                code = "NET_CURRENCY_EXPOSURE_CAP"
            elif "ROLLING_CORRELATION_CLUSTER" in overlap_msg:
                code = "CORRELATED_CLUSTER_CAP"
            elif "OPEN_RISK_USD" in overlap_msg:
                code = "TOTAL_OPEN_RISK_USD_CAP"
            elif "OPEN_RISK_R" in overlap_msg:
                code = "TOTAL_OPEN_RISK_R_CAP"
            return RiskDecision(
                allowed=False,
                action="REJECT",
                code=code,
                reason=overlap_msg,
                metrics=metrics,
            )

        # 10. Per-combination loss >= 2x expected MC max DD -> Auto-move to PROBATION
        if (
            combination_dd_r is not None
            and combination_expected_mc_dd_r is not None
            and float(combination_expected_mc_dd_r) > 0
        ):
            limit_dd_r = 2.0 * float(combination_expected_mc_dd_r)
            if float(combination_dd_r) >= limit_dd_r:
                msg = (
                    f"COMBINATION_PROBATION: Combination #{combination_id} drawdown {float(combination_dd_r):.2f}R "
                    f">= 2x expected MC max DD ({limit_dd_r:.2f}R). Auto-moving to PROBATION."
                )
                if commit_state:
                    self._log_critical_event(
                        db,
                        acc,
                        "Combination Auto-Probation",
                        {
                            "combination_id": combination_id,
                            "dd_r": float(combination_dd_r),
                            "expected_mc_dd_r": float(combination_expected_mc_dd_r),
                            "reason": msg,
                        },
                        now,
                    )
                    db.commit()
                return RiskDecision(
                    allowed=False,
                    action="PROBATION_COMBO",
                    code="COMBINATION_DD_PROBATION",
                    reason=msg,
                    metrics=metrics,
                )

        if commit_state:
            db.commit()

        return RiskDecision(
            allowed=True,
            action="SIZE_DOWN" if sized_down else "OK",
            code="OK",
            reason="OK",
            effective_risk_pct=eff_risk_pct,
            effective_max_dollar_risk=eff_max_dollar,
            metrics=metrics,
        )

    def evaluate_kill_switches(
        self,
        db: Session,
        *,
        mt5_connected: Optional[bool] = None,
        now_dt: Optional[datetime] = None,
        daily_dd_pct_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Single kill-switch evaluator replacing duplicated scheduler DD/disconnect/loss checks.

        Transitions AppSettings.execution_mode -> HALTED and logs CRITICAL SystemHealthEvent if:
          1. MT5 disconnects mid-position for > kill_switch_mt5_disconnect_sec (default 120s).
          2. Daily DD >= daily_dd_limit_pct, Weekly DD >= weekly_dd_limit_pct, or Peak DD >= monthly_dd_limit_pct.
          3. Consecutive closed losses >= kill_switch_max_consecutive_losses.
        """
        now = _as_utc(now_dt) or now_utc()
        st = db.query(AppSettings).filter_by(id=1).first()
        if not st or st.execution_mode == "HALTED":
            return {"tripped": False, "reason": None}

        cfg = RiskGovernorConfig.from_settings(st)
        acc = (st.active_account_type or "DEMO").upper()
        is_conn = mt5_connector.is_connected if mt5_connected is None else bool(mt5_connected)

        tripped_reason: Optional[str] = None
        tripped_type: str = "KILL_SWITCH"

        # 1. MT5 disconnect mid-position > N seconds (scoped to active account, excludes PAPER)
        open_live = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]),
                TradeLedger.account_type == acc,
            )
            .count()
        )
        if open_live > 0 and not is_conn:
            if self._mt5_disconnect_since_utc is None:
                self._mt5_disconnect_since_utc = now
            elapsed = (now - self._mt5_disconnect_since_utc).total_seconds()
            if elapsed >= cfg.mt5_disconnect_sec:
                tripped_type = "MT5_DISCONNECT_MID_POSITION"
                tripped_reason = (
                    f"MT5 disconnected for {int(elapsed)}s (>{cfg.mt5_disconnect_sec}s limit) "
                    f"with {open_live} open position(s)."
                )
        else:
            self._mt5_disconnect_since_utc = None

        # 2. Drawdown & Consecutive Loss kill switches via persisted baselines
        if not tripped_reason:
            snap = account_state_service.get_account_state(db=db, account_type=acc, now_dt=now)
            eq_ok, eq_reason = self.assess_equity_reliability(db, snap)
            explicit_dd = daily_dd_pct_override is not None
            # Never let a glitched reading move baselines/peak (0 equity is ignored by _get_or_create_state)
            state = self._get_or_create_state(db, acc, float(snap.equity or 0.0) if eq_ok else 0.0, cfg, now)
            metrics = self._compute_drawdown_metrics(db, acc, snap, state, cfg, now)

            cur_daily_dd = float(daily_dd_pct_override) if explicit_dd else metrics["daily_dd_pct"]
            # Equity-derived drawdowns only count from a reliable reading; an explicit daily figure is authoritative.
            peak_dd = metrics["peak_dd_pct"] if eq_ok else 0.0
            weekly_dd = metrics["weekly_dd_pct"] if eq_ok else 0.0
            if not eq_ok and not explicit_dd:
                cur_daily_dd = 0.0
                self.reset_breach_streaks(prefix=f"{acc}:")
                if self._last_unreliable_log_utc is None or (now - self._last_unreliable_log_utc).total_seconds() >= 300:
                    self._last_unreliable_log_utc = now
                    logger.warning(
                        f"[RISK GOVERNOR] Drawdown kill switches skipped: equity reading unreliable ({eq_reason}, "
                        f"source={snap.source}, equity={snap.equity})."
                    )

            dd_type: Optional[str] = None
            if peak_dd >= cfg.monthly_dd_limit_pct:
                dd_type = "MONTHLY"
            elif weekly_dd >= cfg.weekly_dd_limit_pct:
                dd_type = "WEEKLY"
            elif cur_daily_dd >= cfg.daily_dd_limit_pct:
                dd_type = "DAILY"
            dd_key = f"{acc}:DD"
            dd_confirmed = True
            if dd_type is not None and not explicit_dd:
                dd_confirmed = self.confirm_breach(dd_key, True)
                if not dd_confirmed:
                    logger.warning(
                        f"[RISK GOVERNOR] {dd_type} drawdown breach observed once "
                        f"(peak {peak_dd:.2f}%, weekly {weekly_dd:.2f}%, daily {cur_daily_dd:.2f}%, equity {snap.equity}); "
                        f"waiting for confirmation on the next check before halting."
                    )
                    dd_type = None
            elif dd_type is None:
                self.confirm_breach(dd_key, False)

            if dd_type == "MONTHLY":
                tripped_type = "MONTHLY_DD_KILL_SWITCH"
                tripped_reason = (
                    f"Peak-to-trough drawdown {peak_dd:.2f}% breached limit {cfg.monthly_dd_limit_pct:.2f}%."
                )
                state.monthly_review_required = True
                state.last_breach_reason = tripped_reason
            elif dd_type == "WEEKLY":
                tripped_type = "WEEKLY_DD_KILL_SWITCH"
                tripped_reason = (
                    f"Weekly drawdown {weekly_dd:.2f}% breached limit {cfg.weekly_dd_limit_pct:.2f}%."
                )
                state.weekly_lock_until_utc = get_broker_week_start_utc(now, offset_sec=cfg.broker_tz_offset_sec) + timedelta(days=7)
                state.weekly_lock_ack_required = True
                state.last_breach_reason = tripped_reason
            elif dd_type == "DAILY":
                tripped_type = "DAILY_DD_KILL_SWITCH"
                tripped_reason = f"Daily drawdown {cur_daily_dd:.2f}% breached limit {cfg.daily_dd_limit_pct:.2f}%."
                state.daily_halt_until_utc = get_broker_midnight_utc(now, offset_sec=cfg.broker_tz_offset_sec) + timedelta(days=1)
                state.last_breach_reason = tripped_reason
            elif cfg.max_consecutive_losses > 0 and metrics["consecutive_losses"] >= cfg.max_consecutive_losses:
                tripped_type = "CONSECUTIVE_LOSS_KILL_SWITCH"
                tripped_reason = (
                    f"{metrics['consecutive_losses']} consecutive losses reached kill-switch limit ({cfg.max_consecutive_losses})."
                )
                latest_loss = metrics.get("latest_loss_time_utc") or now
                state.pause_until_utc = latest_loss + timedelta(hours=cfg.consecutive_loss_pause_hours)
                state.pause_reason = tripped_reason
                state.last_breach_reason = tripped_reason

        if not tripped_reason:
            return {"tripped": False, "reason": None}

        st.execution_mode = "HALTED"
        diag: Dict[str, Any] = {"type": tripped_type, "reason": tripped_reason}
        _loc = locals()
        if _loc.get("snap") is not None:
            _snap = _loc["snap"]
            diag["equity_snapshot"] = {
                "equity": float(_snap.equity or 0.0),
                "source": _snap.source,
                "is_stale": bool(_snap.is_stale),
                "login": getattr(_snap, "login", None),
            }
        if _loc.get("metrics") is not None:
            _m = _loc["metrics"]
            diag["metrics"] = {
                k: _m.get(k)
                for k in ("peak_equity", "daily_baseline_equity", "weekly_baseline_equity", "daily_dd_pct", "weekly_dd_pct", "peak_dd_pct", "consecutive_losses")
            }
        db.add(
            SystemHealthEvent(
                event_time_utc=now,
                account_type=acc,
                component="KILL_SWITCH",
                severity="CRITICAL",
                title=f"Auto-HALT Triggered ({tripped_type})",
                details_json=json.dumps(diag, default=str),
            )
        )
        db.commit()
        logger.critical(f"[RISK GOVERNOR KILL SWITCH] Auto-transitioned execution_mode -> HALTED: {tripped_reason}")
        return {"tripped": True, "type": tripped_type, "reason": tripped_reason}

    def record_operator_resume(
        self, db: Session, account_type: Optional[str] = None, now_dt: Optional[datetime] = None
    ) -> None:
        """
        Operator left HALTED: count only losses closed from now on toward the losing-streak stop.

        A pause the old streak already earned still runs its full length. Drawdown locks are untouched.
        """
        now = _as_utc(now_dt) or now_utc()
        st = db.query(AppSettings).filter_by(id=1).first()
        cfg = RiskGovernorConfig.from_settings(st)
        acc = (account_type or (st.active_account_type if st else "DEMO") or "DEMO").upper()
        snap = account_state_service.get_account_state(db=db, account_type=acc, now_dt=now)
        eq_ok, _ = self.assess_equity_reliability(db, snap)
        state = self._get_or_create_state(db, acc, float(snap.equity or 0.0) if eq_ok else 0.0, cfg, now)
        metrics = self._compute_drawdown_metrics(db, acc, snap, state, cfg, now)
        latest_loss = metrics.get("latest_loss_time_utc")
        if cfg.max_consecutive_losses > 0 and metrics["consecutive_losses"] >= cfg.max_consecutive_losses and latest_loss:
            earned = latest_loss + timedelta(hours=cfg.consecutive_loss_pause_hours)
            current = _as_utc(state.pause_until_utc)
            if earned > now and (current is None or earned > current):
                state.pause_until_utc = earned
                state.pause_reason = f"{metrics['consecutive_losses']} consecutive losses before operator resume."
        state.loss_streak_reset_at_utc = now
        db.commit()
        logger.info(f"[RISK GOVERNOR] Operator resume on {acc}: losing-streak count restarts at {now.isoformat()}")

    def acknowledge_weekly_lock(self, db: Session, account_type: Optional[str] = None) -> Dict[str, Any]:
        """Explicit operator acknowledgement to clear weekly DD lock after Monday rollover."""
        st = db.query(AppSettings).filter_by(id=1).first()
        acc = (account_type or (st.active_account_type if st else "DEMO") or "DEMO").upper()
        state = db.query(RiskGovernorState).filter_by(account_type=acc).first()
        if state:
            state.weekly_lock_ack_required = False
            state.weekly_lock_until_utc = None
            db.commit()
        return {"account_type": acc, "weekly_lock_ack_required": False}

    def acknowledge_monthly_review(self, db: Session, account_type: Optional[str] = None) -> Dict[str, Any]:
        """Explicit operator review acknowledgement to clear monthly/peak-to-trough lock (mode remains HALTED until operator changes it)."""
        st = db.query(AppSettings).filter_by(id=1).first()
        acc = (account_type or (st.active_account_type if st else "DEMO") or "DEMO").upper()
        state = db.query(RiskGovernorState).filter_by(account_type=acc).first()
        if state:
            state.monthly_review_required = False
            snap = account_state_service.get_account_state(db=db, account_type=acc)
            if snap.equity > 0:
                state.peak_equity = Decimal(str(round(snap.equity, 2)))
            db.commit()
        return {"account_type": acc, "monthly_review_required": False}

    def get_status(
        self,
        db: Session,
        account_type: Optional[str] = None,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Return full live RiskGovernor telemetry snapshot for API/UI."""
        now = _as_utc(now_dt) or now_utc()
        st = db.query(AppSettings).filter_by(id=1).first()
        cfg = RiskGovernorConfig.from_settings(st)
        acc = (account_type or (st.active_account_type if st else "DEMO") or "DEMO").upper()
        snap = account_state_service.get_account_state(db=db, account_type=acc, now_dt=now)
        state = self._get_or_create_state(db, acc, float(snap.equity or 0.0), cfg, now)
        metrics = self._compute_drawdown_metrics(db, acc, snap, state, cfg, now)
        db.commit()
        return {
            **metrics,
            "limits": {
                "daily_dd_limit_pct": cfg.daily_dd_limit_pct,
                "weekly_dd_limit_pct": cfg.weekly_dd_limit_pct,
                "monthly_dd_limit_pct": cfg.monthly_dd_limit_pct,
                "max_total_open_risk_pct": cfg.max_total_open_risk_pct,
                "max_margin_usage_pct": cfg.max_margin_usage_pct,
                "max_consecutive_losses": cfg.max_consecutive_losses,
                "consecutive_loss_pause_hours": cfg.consecutive_loss_pause_hours,
                "max_net_currency_exposure": cfg.max_net_currency_exposure,
                "live_small_risk_pct": cfg.live_small_risk_pct,
                "ea_backstop_daily_dd_pct": round(cfg.daily_dd_limit_pct + DEFAULT_EA_BACKSTOP_EXTRA_PCT, 2),
            },
            "locks": {
                "daily_halt_until_utc": state.daily_halt_until_utc.isoformat() if state.daily_halt_until_utc else None,
                "weekly_lock_until_utc": state.weekly_lock_until_utc.isoformat() if state.weekly_lock_until_utc else None,
                "weekly_lock_ack_required": bool(state.weekly_lock_ack_required),
                "monthly_review_required": bool(state.monthly_review_required),
                "pause_until_utc": state.pause_until_utc.isoformat() if state.pause_until_utc else None,
                "pause_reason": state.pause_reason,
                "last_breach_reason": state.last_breach_reason,
                "loss_streak_reset_at_utc": state.loss_streak_reset_at_utc.isoformat() if state.loss_streak_reset_at_utc else None,
            },
        }


risk_governor = RiskGovernor()
