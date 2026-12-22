"""Strategy Lifecycle, Manual Promotion & Automatic Demotion Engine (AIBrain V5 Phase 5 / Section 9).

Non-Negotiable Rules:
  1. Demotion is AUTOMATIC; promotion NEVER is.
     - `auto_evaluate_lifecycle()` automatically demotes degraded combinations to `PROBATION`
       (when live expectancy drops below backtest WF_OOS 95% CI or drawdown > 1.5x MC DD95)
       and `PROBATION -> RETIRED` after 30 trades without recovery (or renewed DD breach).
     - `auto_evaluate_lifecycle()` NEVER promotes any combination; it only surfaces proposals.
  2. Strict step-by-step promotion path (no stage skipping):
     - `BACKTEST_PASSED -> SHADOW` (signal-only, ZERO orders)
     - `SHADOW -> DEMO`: requires >= 14 days (2 weeks) in SHADOW AND >= 30 resolved shadow
       signals with expectancy >= backtest WF_OOS 95% CI lower bound.
     - `DEMO -> LIVE_SMALL`: requires >= 30 closed DEMO trades with live expectancy inside/above
       backtest WF_OOS 95% CI (and > 0), slippage <= 1.5x model, AND explicit manual human
       approval (`manual_approval=True`, human `approved_by`, typed `APPROVE LIVE_SMALL <id>`).
     - `LIVE_SMALL -> LIVE`: requires >= 50 closed LIVE_SMALL trades inside OOS 95% CI, zero
       RiskGovernor breaches, AND explicit manual human approval (`APPROVE LIVE <id>`).
  3. Zero bypass: ALL `DEMO`, `LIVE_SMALL`, `LIVE`, and `PROBATION` orders route strictly
     through `gate_chain.evaluate(...)` (including `RiskGovernor.check_order`) and
     `order_executor.execute_trade_order(...)`. `SHADOW` never sends any order.
  4. Account-level default stays `DEMO`; switching to `LIVE` remains a separate manual step.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from sqlalchemy import desc
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.core.risk_governor import clamp_adaptive_risk_multiplier
from backend.app.db.models import (
    AppSettings,
    Combination,
    CombinationLifecycle,
    CombinationShadowSignal,
    FactoryBacktestResult,
    RiskGovernorState,
    TradeLedger,
    TradingPairBot,
)
from backend.app.strategy_factory.metrics import bootstrap_expectancy_ci

logger = logging.getLogger(__name__)


class ManualApprovalRequiredError(PermissionError):
    """Raised whenever any code path attempts to promote without valid manual human approval."""


class PromotionCriteriaNotMetError(ValueError):
    """Raised when a combination does not satisfy quantitative stage prerequisites."""


class InvalidStageTransitionError(ValueError):
    """Raised when a promotion attempts to skip stages or transition from an invalid state."""


# Automated / non-human identifiers strictly forbidden from approving LIVE_SMALL or LIVE
_AUTOMATED_ACTOR_NAMES = {
    "",
    "auto",
    "automated",
    "system",
    "bot",
    "scheduler",
    "factory",
    "strategy_factory",
    "nightly_job",
    "cron",
    "ai",
    "gemini",
    "worker",
    "ai_research_loop",
    "ai_strategy_lab",
    "strategy_generator",
    "research_scheduler",
}

_AUTOMATED_CALLERS = {
    "auto",
    "auto_evaluate_lifecycle",
    "scheduler",
    "nightly_job",
    "factory",
    "cron",
    "worker",
    "ai_research_loop",
    "ai_strategy_lab",
    "strategy_generator",
    "research_scheduler",
}

VALID_NEXT_PROMOTIONS: Dict[str, Tuple[str, ...]] = {
    "BACKTEST_PASSED": ("SHADOW",),
    "VALIDATED": ("SHADOW",),
    "SHADOW": ("DEMO",),
    "DEMO": ("LIVE_SMALL",),
    "LIVE_SMALL": ("LIVE",),
    "PROBATION": ("DEMO", "LIVE_SMALL", "LIVE"),
}

LIVE_APPROVAL_STAGES = {"LIVE_SMALL", "LIVE"}
ORDER_DISPATCH_STAGES = {"DEMO", "LIVE_SMALL", "LIVE", "PROBATION"}


@dataclass
class PromotionPolicyConfig:
    """Configurable thresholds implementing Plan Section 9 + Phase 5 user rules."""

    shadow_min_days: float = 14.0  # >= 2 weeks in SHADOW
    shadow_min_signals: int = 30  # >= 30 resolved shadow signals
    demo_min_trades: int = 30  # >= 30 closed DEMO trades before proposing LIVE_SMALL
    live_small_min_trades: int = 50  # >= 50 closed LIVE_SMALL trades before proposing LIVE
    probation_retire_trades: int = 30  # >= 30 probation trades without recovery -> RETIRED
    min_demotion_trades: int = 10  # min trades before CI-drop auto-demotion (DD breach is immediate!)
    max_dd_mc_multiplier: float = 1.5  # auto-demote when live DD > 1.5x MC DD95
    max_slippage_multiplier: float = 1.5  # max realized slippage vs modeled slippage
    live_small_risk_pct: float = 0.10  # LIVE_SMALL hard risk cap (0.1% equity)
    probation_risk_multiplier: float = 0.25  # PROBATION risk x 0.25 (or paused if CI upper < 0)


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def expected_live_confirmation_phrase(combination_id: int, target_status: str) -> str:
    return f"APPROVE {target_status.upper()} {int(combination_id)}"


def get_latest_lifecycle(db: Session, combination_id: int) -> Optional[CombinationLifecycle]:
    return (
        db.query(CombinationLifecycle)
        .filter(CombinationLifecycle.combination_id == combination_id)
        .order_by(desc(CombinationLifecycle.id))
        .first()
    )


def get_combination_status(db: Session, combination_id: int) -> str:
    lc = get_latest_lifecycle(db, combination_id)
    return lc.status.upper() if lc else "CANDIDATE"


def get_active_live_combinations(db: Session) -> List[Dict[str, Any]]:
    """Return all combinations whose LATEST lifecycle status is LIVE_SMALL or LIVE."""
    rows = db.query(CombinationLifecycle).order_by(desc(CombinationLifecycle.id)).all()
    latest_by_combo: Dict[int, CombinationLifecycle] = {}
    for r in rows:
        if r.combination_id not in latest_by_combo:
            latest_by_combo[r.combination_id] = r
    active = []
    for cid, lc in latest_by_combo.items():
        if lc.status.upper() in LIVE_APPROVAL_STAGES:
            combo = db.query(Combination).filter(Combination.id == cid).first()
            if combo:
                active.append(
                    {
                        "combination_id": combo.id,
                        "combo_hash": combo.combo_hash,
                        "strategy_id": combo.strategy_id,
                        "symbol": combo.symbol,
                        "signal_tf": combo.signal_tf,
                        "status": lc.status.upper(),
                        "approved_by": lc.approved_by,
                        "approved_at_utc": lc.approved_at_utc.isoformat() if lc.approved_at_utc else None,
                    }
                )
    return active


def get_backtest_benchmark(db: Session, combination_id: int) -> Dict[str, Any]:
    """Load the latest WF_OOS (fallback: HOLDOUT) statistical benchmark for a combination."""
    wf = (
        db.query(FactoryBacktestResult)
        .filter(
            FactoryBacktestResult.combination_id == combination_id,
            FactoryBacktestResult.window_type == "WF_OOS",
        )
        .order_by(desc(FactoryBacktestResult.id))
        .first()
    )
    if wf is None:
        wf = (
            db.query(FactoryBacktestResult)
            .filter(FactoryBacktestResult.combination_id == combination_id)
            .order_by(desc(FactoryBacktestResult.id))
            .first()
        )
    if wf is None:
        return {
            "has_benchmark": False,
            "oos_expectancy_r": 0.0,
            "oos_ci_low": 0.0,
            "oos_ci_high": 0.0,
            "mc_dd95_r": 0.0,
            "oos_trades": 0,
            "score": 0.0,
        }
    return {
        "has_benchmark": True,
        "oos_expectancy_r": float(wf.expectancy_r),
        "oos_ci_low": float(wf.expectancy_ci_low),
        "oos_ci_high": float(wf.expectancy_ci_high),
        "mc_dd95_r": float(wf.mc_dd95_r),
        "oos_trades": int(wf.trades),
        "score": float(wf.score),
    }


def _compute_max_dd_r(r_values: List[float]) -> float:
    if not r_values:
        return 0.0
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in r_values:
        cum += float(r)
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
    return round(max_dd, 4)


def record_shadow_signal(
    db: Session,
    *,
    combination_id: int,
    symbol: str,
    direction: str,
    entry_price: float,
    sl: float,
    tp1: float,
    tp2: float,
    mode: str = "SCALP",
    spread_points: int = 0,
    signal_time_utc: Optional[datetime] = None,
    reason: str = "",
) -> CombinationShadowSignal:
    """Log a signal-only SHADOW trade candidate (strictly ZERO broker orders)."""
    row = CombinationShadowSignal(
        combination_id=int(combination_id),
        symbol=str(symbol).upper(),
        direction=str(direction).upper(),
        mode=str(mode).upper(),
        signal_time_utc=_to_utc(signal_time_utc) or now_utc(),
        entry_price=Decimal(str(round(float(entry_price), 6))),
        sl=Decimal(str(round(float(sl), 6))),
        tp1=Decimal(str(round(float(tp1), 6))),
        tp2=Decimal(str(round(float(tp2), 6))),
        spread_points=int(spread_points),
        resolved=False,
        reason=reason,
    )
    db.add(row)
    db.flush()
    return row


def resolve_shadow_signal(
    db: Session,
    *,
    signal_id: int,
    counterfactual_r: float,
    exit_reason: str = "TP_HIT",
    resolved_at_utc: Optional[datetime] = None,
) -> CombinationShadowSignal:
    row = db.query(CombinationShadowSignal).filter(CombinationShadowSignal.id == signal_id).first()
    if row is None:
        raise ValueError(f"Shadow signal #{signal_id} not found.")
    row.resolved = True
    row.counterfactual_r = Decimal(f"{float(counterfactual_r):.4f}")
    row.exit_reason = str(exit_reason)
    row.resolved_at_utc = _to_utc(resolved_at_utc) or now_utc()
    db.flush()
    return row


_TF_SECONDS = {
    "M1": 60, "M5": 300, "M15": 900, "M30": 1800,
    "H1": 3600, "H2": 7200, "H4": 14400, "D1": 86400, "W1": 604800,
}


def drop_forming_bar(df: Any, timeframe: str, now_dt: datetime) -> Any:
    """Return `df` without its last row when that bar has not closed yet at `now_dt`.

    MT5 `copy_rates_from_pos(..., 0, n)` includes the still-forming candle. Factory backtests only
    ever see closed candles, so live evaluation must do the same (otherwise a breakout can "fire"
    mid-candle and the real close is never evaluated).
    """
    import pandas as pd

    if df is None or not isinstance(df, pd.DataFrame) or len(df) == 0:
        return df
    tf_sec = _TF_SECONDS.get(str(timeframe or "").upper())
    if not tf_sec:
        return df
    col = "time" if "time" in df.columns else ("time_utc" if "time_utc" in df.columns else None)
    if col is None:
        return df
    try:
        last_open = pd.to_datetime(df[col].iloc[-1], utc=True).to_pydatetime()
    except Exception:
        return df
    ref = _to_utc(now_dt) or now_utc()
    if last_open + timedelta(seconds=tf_sec) > ref:
        return df.iloc[:-1]
    return df


class PromotionManager:
    """Manages Phase 5 combination lifecycle, automatic demotion, manual promotion, and execution routing."""

    def __init__(self, policy: Optional[PromotionPolicyConfig] = None) -> None:
        self.policy = policy or PromotionPolicyConfig()

    def evaluate_combination_eligibility(
        self,
        db: Session,
        combination_id: int,
        *,
        now_dt: Optional[datetime] = None,
        seed: int = 42,
    ) -> Dict[str, Any]:
        """Compute full live/shadow/demo metrics, promotion eligibility, and demotion triggers."""
        now = _to_utc(now_dt) or now_utc()
        combo = db.query(Combination).filter(Combination.id == combination_id).first()
        if combo is None:
            raise ValueError(f"Combination #{combination_id} not found.")

        lc = get_latest_lifecycle(db, combination_id)
        status = lc.status.upper() if lc else "CANDIDATE"
        since = _to_utc(lc.status_since_utc) if (lc and lc.status_since_utc) else now
        days_in_stage = round(max(0.0, (now - since).total_seconds() / 86400.0), 3)

        bench = get_backtest_benchmark(db, combination_id)
        oos_ci_low = bench["oos_ci_low"]
        oos_ci_high = bench["oos_ci_high"]
        mc_dd95_r = bench["mc_dd95_r"]
        dd_limit_r = round(self.policy.max_dd_mc_multiplier * mc_dd95_r, 4) if mc_dd95_r > 0 else 0.0

        # Shadow signals summary
        shadow_rows = (
            db.query(CombinationShadowSignal)
            .filter(CombinationShadowSignal.combination_id == combination_id)
            .order_by(CombinationShadowSignal.signal_time_utc.asc())
            .all()
        )
        resolved_shadow = [s for s in shadow_rows if s.resolved and s.counterfactual_r is not None]
        shadow_r_vals = [float(s.counterfactual_r) for s in resolved_shadow]
        if shadow_r_vals:
            sh_exp, sh_ci_lo, sh_ci_hi = bootstrap_expectancy_ci(np.array(shadow_r_vals, dtype=float), n_boot=500, seed=seed)
        else:
            sh_exp, sh_ci_lo, sh_ci_hi = 0.0, 0.0, 0.0

        # Closed TradeLedger rows for this combination (separated by DEMO vs LIVE and stage start)
        closed_trades = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.combination_id == combination_id,
                TradeLedger.status == "CLOSED",
                TradeLedger.r_multiple.isnot(None),
            )
            .order_by(TradeLedger.closed_at_utc.asc(), TradeLedger.id.asc())
            .all()
        )

        demo_trades = [t for t in closed_trades if (t.account_type or "").upper() == "DEMO"]
        live_trades = [t for t in closed_trades if (t.account_type or "").upper() == "LIVE"]
        stage_trades = [
            t for t in closed_trades
            if (_to_utc(t.closed_at_utc) or _to_utc(t.opened_at_utc) or now) >= since
        ]

        # Active performance series depends on current stage
        if status == "DEMO":
            active_rows = demo_trades
        elif status in ("LIVE_SMALL", "LIVE"):
            active_rows = live_trades
        elif status == "PROBATION":
            active_rows = stage_trades
        else:
            active_rows = closed_trades

        active_r = [float(t.r_multiple) for t in active_rows]
        if active_r:
            live_exp, live_ci_lo, live_ci_hi = bootstrap_expectancy_ci(np.array(active_r, dtype=float), n_boot=500, seed=seed)
        else:
            live_exp, live_ci_lo, live_ci_hi = 0.0, 0.0, 0.0
        live_max_dd_r = _compute_max_dd_r(active_r)

        # Average realized slippage vs modeled slippage (0.5 * entry_spread_points)
        slip_ratios: List[float] = []
        for t in active_rows:
            sp = max(1, int(t.entry_spread_points or 20))
            modeled_slip = max(1.0, 0.5 * sp)
            realized_slip = abs(float(t.slippage_points or 0))
            slip_ratios.append(realized_slip / modeled_slip)
        avg_slippage_ratio = round(float(np.mean(slip_ratios)), 3) if slip_ratios else 0.0

        # Check RiskGovernor breaches during LIVE_SMALL
        rg_breach_active = False
        if status == "LIVE_SMALL":
            rg_live = db.query(RiskGovernorState).filter_by(account_type="LIVE").first()
            if rg_live and (
                rg_live.weekly_lock_ack_required
                or rg_live.monthly_review_required
                or (rg_live.last_breach_reason and rg_live.updated_at_utc and _to_utc(rg_live.updated_at_utc) >= since)
            ):
                rg_breach_active = True

        # Determine next-stage eligibility & blockers
        next_stage: Optional[str] = None
        eligible_for_proposal = False
        blockers: List[str] = []

        if status in ("BACKTEST_PASSED", "VALIDATED"):
            next_stage = "SHADOW"
            eligible_for_proposal = True
        elif status == "SHADOW":
            next_stage = "DEMO"
            if days_in_stage < self.policy.shadow_min_days:
                blockers.append(f"SHADOW_MIN_DAYS_NOT_MET ({days_in_stage:.1f}d < {self.policy.shadow_min_days:.0f}d)")
            if len(resolved_shadow) < self.policy.shadow_min_signals:
                blockers.append(
                    f"SHADOW_MIN_SIGNALS_NOT_MET ({len(resolved_shadow)} resolved < {self.policy.shadow_min_signals})"
                )
            if resolved_shadow and bench["has_benchmark"] and sh_exp < oos_ci_low:
                blockers.append(f"SHADOW_EXPECTANCY_BELOW_OOS_CI ({sh_exp:.4f}R < {oos_ci_low:.4f}R)")
            eligible_for_proposal = len(blockers) == 0
        elif status == "DEMO":
            next_stage = "LIVE_SMALL"
            if len(demo_trades) < self.policy.demo_min_trades:
                blockers.append(f"DEMO_MIN_TRADES_NOT_MET ({len(demo_trades)} < {self.policy.demo_min_trades})")
            if bench["has_benchmark"] and live_exp < oos_ci_low:
                blockers.append(f"DEMO_EXPECTANCY_BELOW_OOS_CI ({live_exp:.4f}R < {oos_ci_low:.4f}R)")
            if len(demo_trades) >= self.policy.demo_min_trades and live_exp <= 0.0:
                blockers.append(f"DEMO_EXPECTANCY_NOT_POSITIVE ({live_exp:.4f}R <= 0)")
            if avg_slippage_ratio > self.policy.max_slippage_multiplier:
                blockers.append(
                    f"DEMO_SLIPPAGE_EXCEEDS_MODEL ({avg_slippage_ratio:.2f}x > {self.policy.max_slippage_multiplier:.2f}x)"
                )
            if dd_limit_r > 0 and live_max_dd_r > dd_limit_r:
                blockers.append(f"DEMO_DD_EXCEEDS_LIMIT ({live_max_dd_r:.2f}R > {dd_limit_r:.2f}R)")
            eligible_for_proposal = len(blockers) == 0
        elif status == "LIVE_SMALL":
            next_stage = "LIVE"
            if len(live_trades) < self.policy.live_small_min_trades:
                blockers.append(
                    f"LIVE_SMALL_MIN_TRADES_NOT_MET ({len(live_trades)} < {self.policy.live_small_min_trades})"
                )
            if bench["has_benchmark"] and live_exp < oos_ci_low:
                blockers.append(f"LIVE_SMALL_EXPECTANCY_BELOW_OOS_CI ({live_exp:.4f}R < {oos_ci_low:.4f}R)")
            if rg_breach_active:
                blockers.append("RISK_GOVERNOR_LIMIT_BREACH_IN_LIVE_SMALL")
            if dd_limit_r > 0 and live_max_dd_r > dd_limit_r:
                blockers.append(f"LIVE_SMALL_DD_EXCEEDS_LIMIT ({live_max_dd_r:.2f}R > {dd_limit_r:.2f}R)")
            eligible_for_proposal = len(blockers) == 0

        # Evaluate automatic demotion triggers
        demotion_action: Optional[str] = None
        demotion_reasons: List[str] = []

        if status in ("DEMO", "LIVE_SMALL", "LIVE"):
            if dd_limit_r > 0 and live_max_dd_r > dd_limit_r:
                demotion_reasons.append(
                    f"DRAWDOWN_EXCEEDS_1.5X_MC_DD95 ({live_max_dd_r:.2f}R > {dd_limit_r:.2f}R = 1.5x {mc_dd95_r:.2f}R)"
                )
            if len(active_r) >= self.policy.min_demotion_trades:
                if bench["has_benchmark"] and live_exp < oos_ci_low:
                    demotion_reasons.append(
                        f"LIVE_EXPECTANCY_BELOW_OOS_CI ({live_exp:.4f}R < {oos_ci_low:.4f}R over {len(active_r)} trades)"
                    )
                elif live_ci_hi < 0.0:
                    demotion_reasons.append(
                        f"LIVE_CI_UPPER_NEGATIVE (ci_high={live_ci_hi:.4f}R < 0 over {len(active_r)} trades)"
                    )
            if demotion_reasons:
                demotion_action = "PROBATION"
        elif status == "PROBATION":
            if dd_limit_r > 0 and live_max_dd_r > dd_limit_r:
                demotion_reasons.append(
                    f"PROBATION_DD_EXCEEDS_1.5X_MC_DD95 ({live_max_dd_r:.2f}R > {dd_limit_r:.2f}R)"
                )
            if len(active_r) >= self.policy.probation_retire_trades:
                if (bench["has_benchmark"] and live_exp < oos_ci_low) or live_exp <= 0.0 or live_ci_hi < 0.0:
                    demotion_reasons.append(
                        f"PROBATION_FAILED_TO_RECOVER ({live_exp:.4f}R over {len(active_r)} probation trades)"
                    )
            if demotion_reasons:
                demotion_action = "RETIRED"

        return {
            "combination_id": combo.id,
            "combo_hash": combo.combo_hash,
            "strategy_id": combo.strategy_id,
            "symbol": combo.symbol,
            "signal_tf": combo.signal_tf,
            "status": status,
            "status_since_utc": since.isoformat(),
            "days_in_stage": days_in_stage,
            "approved_by": lc.approved_by if lc else None,
            "approved_at_utc": lc.approved_at_utc.isoformat() if (lc and lc.approved_at_utc) else None,
            "benchmark": bench,
            "dd_demotion_limit_r": dd_limit_r,
            "shadow": {
                "total_signals": len(shadow_rows),
                "resolved_signals": len(resolved_shadow),
                "expectancy_r": sh_exp,
                "ci_low": sh_ci_lo,
                "ci_high": sh_ci_hi,
                "min_days_required": self.policy.shadow_min_days,
                "min_signals_required": self.policy.shadow_min_signals,
            },
            "live": {
                "demo_trades": len(demo_trades),
                "live_trades": len(live_trades),
                "stage_trades": len(active_r),
                "expectancy_r": live_exp,
                "ci_low": live_ci_lo,
                "ci_high": live_ci_hi,
                "max_dd_r": live_max_dd_r,
                "avg_slippage_ratio": avg_slippage_ratio,
            },
            "next_stage": next_stage,
            "eligible_for_proposal": eligible_for_proposal,
            "requires_manual_live_approval": next_stage in LIVE_APPROVAL_STAGES,
            "required_confirmation_phrase": (
                expected_live_confirmation_phrase(combo.id, next_stage)
                if next_stage in LIVE_APPROVAL_STAGES
                else None
            ),
            "promotion_blockers": blockers,
            "demotion_action": demotion_action,
            "demotion_reasons": demotion_reasons,
        }

    def auto_evaluate_lifecycle(
        self,
        db: Session,
        *,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Automatic lifecycle pass: DEMOTION IS AUTOMATIC; PROMOTION NEVER IS.

        Inspects every combination in `SHADOW`, `DEMO`, `LIVE_SMALL`, `LIVE`, `PROBATION`,
        or `BACKTEST_PASSED`:
          - Automatically transitions degraded combos to `PROBATION` or `RETIRED`.
          - NEVER promotes any combination upward; only records non-executing proposals.
        """
        now = _to_utc(now_dt) or now_utc()
        combos = db.query(Combination).all()
        demotions: List[Dict[str, Any]] = []
        proposals: List[Dict[str, Any]] = []

        for c in combos:
            ev = self.evaluate_combination_eligibility(db, c.id, now_dt=now)
            if ev["demotion_action"] in ("PROBATION", "RETIRED"):
                target = ev["demotion_action"]
                reason = f"AUTO_DEMOTION ({ev['status']} -> {target}): {'; '.join(ev['demotion_reasons'])}"
                lc = CombinationLifecycle(
                    combination_id=c.id,
                    status=target,
                    status_since_utc=now,
                    reason=reason,
                    approved_by=None,
                    approved_at_utc=None,
                    metadata_json=json.dumps(
                        {
                            "trigger": "AUTO_DEMOTION",
                            "previous_status": ev["status"],
                            "demotion_reasons": ev["demotion_reasons"],
                            "live": ev["live"],
                            "benchmark": ev["benchmark"],
                        }
                    ),
                )
                db.add(lc)
                demotions.append(
                    {
                        "combination_id": c.id,
                        "from_status": ev["status"],
                        "to_status": target,
                        "reasons": ev["demotion_reasons"],
                    }
                )
            elif ev["eligible_for_proposal"] and ev["next_stage"]:
                proposals.append(
                    {
                        "combination_id": c.id,
                        "current_status": ev["status"],
                        "proposed_next_stage": ev["next_stage"],
                        "requires_manual_live_approval": ev["requires_manual_live_approval"],
                    }
                )

        if demotions:
            db.commit()

        return {
            "evaluated_at_utc": now.isoformat(),
            "combinations_checked": len(combos),
            "auto_promotions_count": 0,  # Hard invariant: promotion is NEVER automatic
            "demotions": demotions,
            "promotion_proposals": proposals,
        }

    def promote_combination(
        self,
        db: Session,
        *,
        combination_id: int,
        target_status: str,
        approved_by: Optional[str],
        manual_approval: bool = False,
        confirmation_text: Optional[str] = None,
        reason: Optional[str] = None,
        caller: str = "operator_api",
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Manually promote a combination one stage forward after enforcing all Phase 5 gates.

        HARD INVARIANT:
          - No automated caller (`caller` in `_AUTOMATED_CALLERS`) may EVER promote.
          - Promoting to `LIVE_SMALL` or `LIVE` strictly requires:
              * `manual_approval=True`
              * non-empty human `approved_by` (never automated/system/bot)
              * exact typed `confirmation_text == "APPROVE <TARGET> <combination_id>"`
          - Logs `approved_by` and `approved_at_utc` in append-only `combination_lifecycle`.
        """
        now = _to_utc(now_dt) or now_utc()
        target = str(target_status or "").strip().upper()
        caller_l = str(caller or "").strip().lower()
        actor = str(approved_by or "").strip()

        if caller_l in _AUTOMATED_CALLERS:
            raise ManualApprovalRequiredError(
                f"Automated caller '{caller}' is forbidden from promoting combination #{combination_id} to '{target}'. "
                "Demotion is automatic; promotion requires manual operator approval."
            )

        if actor.lower() in _AUTOMATED_ACTOR_NAMES:
            raise ManualApprovalRequiredError(
                f"Manual operator identifier required for promotion to '{target}' (got '{actor}')."
            )

        if not manual_approval:
            raise ManualApprovalRequiredError(
                f"Explicit manual_approval=True is required to promote combination #{combination_id} to '{target}'."
            )

        if target in LIVE_APPROVAL_STAGES:
            expected_phrase = expected_live_confirmation_phrase(combination_id, target)
            provided = str(confirmation_text or "").strip().upper()
            if provided != expected_phrase:
                raise ManualApprovalRequiredError(
                    f"Manual typed confirmation required for {target}. Expected exact phrase: '{expected_phrase}'."
                )

        ev = self.evaluate_combination_eligibility(db, combination_id, now_dt=now)
        current = ev["status"]

        allowed_targets = VALID_NEXT_PROMOTIONS.get(current, ())
        if target not in allowed_targets:
            raise InvalidStageTransitionError(
                f"Invalid promotion transition '{current}' -> '{target}' for combination #{combination_id}. "
                f"Allowed next stage(s): {list(allowed_targets) or 'NONE'}."
            )

        # Enforce quantitative stage prerequisites
        if current == "PROBATION":
            # Recovery from PROBATION requires active trades back inside OOS CI and DD within limit
            bench = ev["benchmark"]
            live = ev["live"]
            if live["stage_trades"] < 10:
                raise PromotionCriteriaNotMetError(
                    f"PROBATION recovery requires >= 10 trades (got {live['stage_trades']})."
                )
            if bench["has_benchmark"] and live["expectancy_r"] < bench["oos_ci_low"]:
                raise PromotionCriteriaNotMetError(
                    f"PROBATION expectancy ({live['expectancy_r']:.4f}R) still below OOS CI lower bound ({bench['oos_ci_low']:.4f}R)."
                )
            if ev["dd_demotion_limit_r"] > 0 and live["max_dd_r"] > ev["dd_demotion_limit_r"]:
                raise PromotionCriteriaNotMetError(
                    f"PROBATION drawdown ({live['max_dd_r']:.2f}R) exceeds limit ({ev['dd_demotion_limit_r']:.2f}R)."
                )
        elif not ev["eligible_for_proposal"]:
            raise PromotionCriteriaNotMetError(
                f"Combination #{combination_id} cannot be promoted '{current}' -> '{target}': "
                f"{'; '.join(ev['promotion_blockers'])}"
            )

        audit_meta = {
            "from_status": current,
            "to_status": target,
            "caller": caller,
            "manual_approval": True,
            "approved_by": actor,
            "approved_at_utc": now.isoformat(),
            "benchmark": ev["benchmark"],
            "shadow": ev["shadow"],
            "live": ev["live"],
        }
        lc = CombinationLifecycle(
            combination_id=combination_id,
            status=target,
            status_since_utc=now,
            reason=reason or f"Manual promotion {current} -> {target} approved by {actor}",
            approved_by=actor,
            approved_at_utc=now,
            metadata_json=json.dumps(audit_meta),
        )
        db.add(lc)
        db.commit()

        return {
            "combination_id": combination_id,
            "from_status": current,
            "status": target,
            "approved_by": actor,
            "approved_at_utc": now.isoformat(),
            "reason": lc.reason,
        }

    def resolve_stage_risk_params(
        self,
        db: Session,
        combination_id: int,
        *,
        base_risk_pct: float,
        learned_multiplier: float = 1.0,
    ) -> Tuple[bool, float, float, str]:
        """Compute effective `(allowed, effective_risk_pct, effective_multiplier, reason)` for a combination's stage."""
        status = get_combination_status(db, combination_id)
        mult = clamp_adaptive_risk_multiplier(learned_multiplier)

        if status == "SHADOW":
            return False, 0.0, 0.0, "SHADOW_SIGNAL_ONLY"
        if status not in ORDER_DISPATCH_STAGES:
            return False, 0.0, 0.0, f"BLOCKED_LIFECYCLE_STAGE:{status}"

        if status == "LIVE_SMALL":
            st = db.query(AppSettings).filter_by(id=1).first()
            cap = float(getattr(st, "live_small_risk_pct", self.policy.live_small_risk_pct) or self.policy.live_small_risk_pct)
            eff_pct = min(float(base_risk_pct), cap)
            return True, eff_pct, mult, "OK_LIVE_SMALL"

        if status == "PROBATION":
            ev = self.evaluate_combination_eligibility(db, combination_id)
            if ev["live"]["stage_trades"] >= 5 and ev["live"]["ci_high"] < 0.0:
                return False, 0.0, 0.0, "PROBATION_PAUSED_NEGATIVE_CI"
            prob_mult = min(mult, float(self.policy.probation_risk_multiplier))
            return True, float(base_risk_pct), prob_mult, "OK_PROBATION_REDUCED"

        return True, float(base_risk_pct), mult, f"OK_{status}"

    async def dispatch_combination_signal(
        self,
        db: Session,
        *,
        combination_id: int,
        symbol: str,
        direction: str,
        entry_price: float,
        sl: float,
        tp1: float,
        tp2: float,
        mode: str = "SCALP",
        spread_points: int = 20,
        htf_bias_consensus: str = "BULLISH",
        m15_atr_14: float = 0.0,
        learned_multiplier: float = 1.0,
        reason: str = "",
        now_dt: Optional[datetime] = None,
        targets: Optional[List[float]] = None,
        exit_profile: Optional[Dict[str, Any]] = None,
        signal_tf: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Route a combination signal strictly according to its Phase 5 lifecycle stage.

        - SHADOW: logs signal ONLY (`CombinationShadowSignal`), NEVER sends any order.
        - DEMO: requires active account `DEMO`; ALWAYS runs `gate_chain` (incl. `RiskGovernor`)
          and `order_executor.execute_trade_order` (zero bypass).
        - LIVE_SMALL / LIVE / PROBATION: ALWAYS runs `gate_chain` + `RiskGovernor` + `order_executor`
          with stage-appropriate risk cap (`0.1%` for LIVE_SMALL, `<= 0.25x` for PROBATION).
        - All other stages (`BACKTEST_PASSED`, `CANDIDATE`, `REJECTED`, `RETIRED`): blocked.
        """
        from backend.app.ai_brain.gate_chain import GateCapabilities, TradeCandidate, gate_chain
        from backend.app.mt5_bridge.order_executor import order_executor

        status = get_combination_status(db, combination_id)

        # 1. SHADOW: signal-only, ZERO orders ever dispatched
        if status == "SHADOW":
            sig_row = record_shadow_signal(
                db,
                combination_id=combination_id,
                symbol=symbol,
                direction=direction,
                entry_price=entry_price,
                sl=sl,
                tp1=tp1,
                tp2=tp2,
                mode=mode,
                spread_points=spread_points,
                signal_time_utc=now_dt,
                reason=reason,
            )
            db.commit()
            return {
                "status": "SHADOW_LOGGED_ONLY",
                "dispatched": False,
                "combination_id": combination_id,
                "lifecycle_status": status,
                "shadow_signal_id": sig_row.id,
            }

        # 2. Block non-dispatchable stages (including BACKTEST_PASSED!)
        if status not in ORDER_DISPATCH_STAGES:
            return {
                "status": "BLOCKED_LIFECYCLE_STAGE",
                "dispatched": False,
                "combination_id": combination_id,
                "lifecycle_status": status,
                "reason": f"Stage '{status}' is not allowed to place orders.",
            }

        st = db.query(AppSettings).filter_by(id=1).first()
        active_acc = (st.active_account_type if st else "DEMO").upper()
        exec_mode = (st.execution_mode if st else "MONITOR").upper()

        # 3. Account-stage isolation: DEMO combos NEVER execute on LIVE; LIVE combos respect live_edge_gate
        if status == "DEMO" and active_acc != "DEMO":
            return {
                "status": "BLOCKED_ACCOUNT_STAGE_MISMATCH",
                "dispatched": False,
                "combination_id": combination_id,
                "lifecycle_status": status,
                "reason": f"DEMO-stage combination #{combination_id} cannot execute while active account is '{active_acc}'.",
            }
        if status in LIVE_APPROVAL_STAGES and active_acc == "LIVE":
            from backend.app.ai_brain.learning.scorecard_engine import check_live_edge_gate

            edge_chk = check_live_edge_gate(
                db,
                account_type=active_acc,
                execution_mode=exec_mode,
                now_dt=now_dt,
            )
            if not edge_chk.get("allowed", False):
                return {
                    "status": edge_chk.get("status_code", "LIVE_EDGE_GATE_BLOCKED"),
                    "dispatched": False,
                    "combination_id": combination_id,
                    "lifecycle_status": status,
                    "reason": edge_chk.get("reason", "Blocked by live_edge_gate."),
                }

        pair = db.query(TradingPairBot).filter(TradingPairBot.symbol == symbol.upper()).first()
        base_risk_pct = float(
            (pair.risk_pct_swing if mode.upper() == "SWING" else pair.risk_pct_scalp) if pair else Decimal("0.50")
        )
        stage_ok, eff_risk_pct, eff_mult, stage_msg = self.resolve_stage_risk_params(
            db,
            combination_id,
            base_risk_pct=base_risk_pct,
            learned_multiplier=learned_multiplier,
        )
        if not stage_ok:
            return {
                "status": stage_msg,
                "dispatched": False,
                "combination_id": combination_id,
                "lifecycle_status": status,
                "reason": f"Combination #{combination_id} blocked by stage risk policy: {stage_msg}",
            }

        # Scale multiplier to honor LIVE_SMALL 0.1% cap cleanly via single RiskGovernor/GateChain path
        if base_risk_pct > 0 and eff_risk_pct < base_risk_pct:
            eff_mult = clamp_adaptive_risk_multiplier(eff_mult * (eff_risk_pct / base_risk_pct))

        # 4. MANDATORY full GateChain + RiskGovernor evaluation (ZERO bypass!)
        candidate = TradeCandidate(
            symbol=symbol.upper(),
            direction=direction.upper(),
            mode=mode.upper(),
            entry=float(entry_price),
            sl=float(sl),
            tp1=float(tp1),
            tp2=float(tp2),
            spread_points=int(spread_points),
            m15_atr_14=float(m15_atr_14),
            htf_consensus=htf_bias_consensus,
            # The counter-trend gate reads htf_bias; left unset it is NEUTRAL_WAIT and blocks every Lab signal
            htf_bias=htf_bias_consensus,
            risk_pct=eff_risk_pct,
            account_type=active_acc,
            source=f"FACTORY_{status}",
            ref_time_utc=_to_utc(now_dt) or now_utc(),
        )
        gate_res = gate_chain.evaluate(
            candidate=candidate,
            capabilities=GateCapabilities.for_plan_dispatch(),
            db=db,
            pair=pair,
            settings_row=st,
            risk_multiplier=eff_mult,
        )
        if not gate_res.allowed:
            return {
                "status": gate_res.status_code,
                "dispatched": False,
                "combination_id": combination_id,
                "lifecycle_status": status,
                "gate_result": gate_res.to_summary_dict(),
                "reason": gate_res.primary_reason,
            }

        # A strategy the user paused or retired in the wallet must not trade, whatever its lifecycle row says
        from backend.app.db.models import StrategyWallet as _WalletModel

        _wallet_rows = db.query(_WalletModel).filter(_WalletModel.combination_id == combination_id).all()
        if _wallet_rows and not any(
            w.demo_enabled and w.status in ("DEMO_ACTIVE", "PROBATION") for w in _wallet_rows
        ) and status in ("DEMO", "PROBATION"):
            return {
                "status": "WALLET_DISABLED",
                "dispatched": False,
                "combination_id": combination_id,
                "lifecycle_status": status,
                "reason": "This strategy is paused or retired in the Strategy Lab.",
            }

        # StrategyWallet PROBATION guardrails: DEMO-only (NEVER LIVE), max 1 open trade, min lot only
        from backend.app.db.models import StrategyWallet
        _wallet_row = (
            db.query(StrategyWallet)
            .filter(
                StrategyWallet.combination_id == combination_id,
                # An unproven strategy keeps its trial limits even if its card was relabelled by a pause/start click
                StrategyWallet.status.in_(("PROBATION", "DEMO_ACTIVE") if status == "PROBATION" else ("PROBATION",)),
            )
            .first()
        )
        if _wallet_row is not None:
            if active_acc != "DEMO":
                return {
                    "status": "PROBATION_DEMO_ONLY",
                    "dispatched": False,
                    "combination_id": combination_id,
                    "lifecycle_status": status,
                    "reason": f"PROBATION wallet #{_wallet_row.id} is strictly DEMO-only (never LIVE).",
                }
            _open_prob = (
                db.query(TradeLedger)
                .filter(
                    TradeLedger.combination_id == combination_id,
                    TradeLedger.status.in_(["OPEN", "PARTIAL_TP1"]),
                )
                .count()
            )
            if _open_prob >= 1:
                return {
                    "status": "PROBATION_MAX_1_OPEN",
                    "dispatched": False,
                    "combination_id": combination_id,
                    "lifecycle_status": status,
                    "reason": f"PROBATION wallet #{_wallet_row.id} already has {_open_prob} open trade (max 1).",
                }

        # 5. Dispatch through single OrderExecutor (with write-ahead + RiskGovernor enforcement)
        _dispatch_lots = float(gate_res.computed_lots)
        if _wallet_row is not None and getattr(_wallet_row, "min_lot_only", True):
            from backend.app.core.instruments import get_symbol_spec as _get_sym_spec
            _spec_min = float(getattr(_get_sym_spec(symbol.upper()), "min_lot", 0.01) or 0.01)
            _dispatch_lots = min(_dispatch_lots, _spec_min) if _dispatch_lots > 0 else _spec_min
        magic = 2001 if mode.upper() == "SWING" else 1001
        idem_key = f"FACTORY_{status}_C{combination_id}_{symbol.upper()}_{int((_to_utc(now_dt) or now_utc()).timestamp())}"
        exec_res = await order_executor.execute_auto_order(
            symbol=symbol.upper(),
            mode=mode.upper(),
            magic=magic,
            direction=direction.upper(),
            lots=_dispatch_lots,
            entry=float(entry_price),
            sl=float(sl),
            tp1=float(tp1),
            tp2=float(tp2),
            account_type=active_acc,
            db=db,
            atr14=float(m15_atr_14),
            risk_multiplier=eff_mult,
            risk_pct_override=eff_risk_pct,
            idempotency_key=idem_key,
            write_ahead=True,
            require_auto_mode=True,
            signal_source=f"FACTORY_{status}",
            cap_tp_distance=not targets,
        )
        # Link combination_id onto created TradeLedger row if present
        if getattr(exec_res, "ledger_id", None):
            t_row = db.query(TradeLedger).filter(TradeLedger.id == exec_res.ledger_id).first()
            if t_row is not None:
                t_row.combination_id = combination_id
                t_row.signal_tf = signal_tf
                if targets:
                    t_row.targets_json = json.dumps([float(t) for t in targets])
                if exit_profile:
                    t_row.exit_profile_json = json.dumps(exit_profile)
                db.commit()

        return {
            "status": exec_res.status,
            "dispatched": bool(exec_res.ok),
            "combination_id": combination_id,
            "lifecycle_status": status,
            "effective_risk_multiplier": eff_mult,
            "gate_result": gate_res.to_summary_dict(),
            "order_result": {
                "ok": exec_res.ok,
                "status": exec_res.status,
                "ticket": exec_res.ticket,
                "lots": exec_res.lots,
                "ledger_id": exec_res.ledger_id,
                "message": exec_res.message,
            },
        }

    def _arbitrate_factory_signal(
        self,
        db: Session,
        *,
        symbol: str,
        combo: Any,
        stage: str,
        mode: str,
        plan: Dict[str, Any],
        signal_tf: str,
        bar_dt: datetime,
        htf_bias: str,
        now: datetime,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Run a factory signal through StrategyArbiter against recent Gemini EXECUTE plans on the symbol."""
        from backend.app.ai_brain.strategy_arbiter import SignalCandidate, strategy_arbiter
        from backend.app.db.models import GeminiAnalysisReport, TradePlan

        try:
            st = db.query(AppSettings).filter_by(id=1).first()
            base_u = symbol.rstrip("#").upper()
            direction = str(plan["direction"]).upper()
            bar_iso = bar_dt.isoformat()
            factory_cand = SignalCandidate(
                symbol=symbol,
                mode=mode,
                direction=direction,
                source="FACTORY_COMBINATION",
                strategy_id=None,
                strategy_name=f"factory#{combo.id}:{combo.strategy_id}",
                timeframe=signal_tf,
                bar_time=bar_iso,
                entry=float(plan["entry_price"]),
                sl=float(plan["sl"]),
                tp1=float(plan["tp1"]),
                tp2=float(plan["tp2"]),
                score=0.70 if stage in ("LIVE", "LIVE_SMALL") else 0.65,
                confidence=0.65,
                reason=f"Factory {stage} combination #{combo.id}",
            )
            candidates = [factory_cand]

            # Competing Gemini EXECUTE plans on this symbol within the last 30 minutes
            since = now - timedelta(minutes=30)
            for rep in (
                db.query(GeminiAnalysisReport)
                .filter(
                    GeminiAnalysisReport.scanned_at_utc >= since.replace(tzinfo=None),
                    GeminiAnalysisReport.decision.like("EXECUTE%"),
                )
                .order_by(GeminiAnalysisReport.id.desc())
                .limit(20)
                .all()
            ):
                if str(rep.symbol or "").rstrip("#").upper() != base_u or not rep.entry_price or not rep.stop_loss:
                    continue
                r_entry = float(rep.entry_price)
                r_sl = float(rep.stop_loss)
                r_mode = str(rep.recommended_mode or "").upper()
                if r_mode not in ("SCALP", "SWING"):
                    r_mode = "SWING" if "SWING" in str(rep.decision) else "SCALP"
                candidates.append(
                    SignalCandidate(
                        symbol=symbol,
                        mode=r_mode,
                        direction="BUY" if r_sl < r_entry else "SELL",
                        source="GEMINI_PLAN",
                        strategy_name="gemini_supervisor",
                        timeframe="M15",
                        bar_time=bar_iso,
                        entry=r_entry,
                        sl=r_sl,
                        tp1=float(rep.tp1 or 0.0),
                        tp2=float(rep.tp2 or 0.0),
                        score=float(rep.confidence or 0.5),
                        confidence=float(rep.confidence or 0.5),
                        reason=f"Gemini report #{rep.id}",
                    )
                )
                break  # newest Gemini plan only

            # Active swing direction (open swing trade or armed swing plan on this symbol)
            active_swing_dir = None
            for t_sw in db.query(TradeLedger).filter(
                TradeLedger.status.in_(["OPEN", "PARTIAL_TP1", "PENDING"]),
                TradeLedger.mode == "SWING",
                TradeLedger.account_type != "PAPER",
            ).all():
                if str(t_sw.symbol or "").rstrip("#").upper() == base_u:
                    active_swing_dir = t_sw.direction
                    break
            if active_swing_dir is None:
                for p_sw in db.query(TradePlan).filter_by(status="ARMED", mode="SWING").all():
                    if str(p_sw.symbol or "").rstrip("#").upper() == base_u:
                        active_swing_dir = p_sw.direction
                        break

            decision = strategy_arbiter.arbitrate(
                candidates=candidates,
                htf_consensus=htf_bias,
                short_horizon_targets=None,
                active_swing_direction=active_swing_dir,
                scalp_swing_policy=str(getattr(st, "scalp_swing_policy", "SWING_OWNS_DIRECTION") or "SWING_OWNS_DIRECTION"),
                dedupe_window_bars=int(getattr(st, "arbiter_dedupe_bars", 2) or 2),
                conflict_score_margin=float(getattr(st, "arbiter_conflict_margin", 0.20) or 0.20),
                db=db,
                bar_time=bar_iso,
            )
            dec_dict = decision.to_dict()
            if decision.decision != "PROCEED" or decision.selected is None:
                return False, decision.reason or "Arbiter WAIT", dec_dict
            if decision.selected.source != "FACTORY_COMBINATION":
                return False, f"Arbiter selected {decision.selected.source} over factory signal", dec_dict
            return True, "PROCEED", dec_dict
        except Exception as exc:
            logger.warning(f"Factory arbiter check failed for combination #{getattr(combo, 'id', '?')}: {exc}")
            return False, f"ARBITER_ERROR: {exc}", {}

    def active_signal_timeframes(self, db: Session, symbol: str) -> List[str]:
        """Signal timeframes of the strategies that may signal on `symbol` now (for deeper bar history)."""
        base_u = symbol.strip().upper().rstrip("#")
        active = {"SHADOW"} | set(ORDER_DISPATCH_STAGES)
        return sorted(
            {
                str(c.signal_tf or "M15").upper()
                for c in db.query(Combination).filter(Combination.symbol.in_([base_u, f"{base_u}#"])).all()
                if get_combination_status(db, c.id) in active
            }
        )

    def reset_live_eval_cache(self) -> None:
        """Clear in-memory per-bar dedupe cache used by `evaluate_active_combinations_for_symbol`."""
        self._last_evaluated_bar_key: Dict[int, str] = {}

    async def evaluate_active_combinations_for_symbol(
        self,
        db: Session,
        *,
        symbol: str,
        timeframe_dfs: Dict[str, Any],
        spread_points: int = 20,
        htf_bias_consensus: str = "NEUTRAL",
        m15_atr_14: float = 0.0,
        exec_mode: str = "MONITOR",
        now_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Evaluate all active promoted combinations (SHADOW/DEMO/LIVE_SMALL/LIVE/PROBATION) on `symbol`.

        Wired directly from `scheduler.execute_pair_scan` so Phase 4/5 combinations emit SHADOW signals
        and route DEMO/LIVE signals strictly through `dispatch_combination_signal` (GateChain + RiskGovernor).
        - SHADOW combinations ALWAYS log `CombinationShadowSignal` (ZERO orders) even in MONITOR/COPILOT mode.
        - Order-dispatch stages (`DEMO`, `LIVE_SMALL`, `LIVE`, `PROBATION`) NEVER dispatch in HALTED/MONITOR/COPILOT.
        - `BACKTEST_PASSED`, `CANDIDATE`, `REJECTED`, `INSUFFICIENT_DATA`, `RETIRED` are strictly skipped.
        """
        import pandas as pd
        from backend.app.core.instruments import infer_session_tag
        from backend.app.execution.strategy_adapters import get_strategy
        from backend.app.execution.trade_rules import (
            EntryRuleConfig,
            SLRuleConfig,
            TPRuleConfig,
            build_parameterised_trade_plan,
        )
        from backend.app.strategy_factory.strategy_generator import hydrate_invented_setup_adapter
        from backend.app.strategy_factory.worker import _session_matches, _to_utc_dt
        from backend.app.strategy_lab.indicators import atr as calc_atr, ema as calc_ema

        if not hasattr(self, "_last_evaluated_bar_key"):
            self._last_evaluated_bar_key = {}

        sym_u = symbol.strip().upper()
        base_u = sym_u.rstrip("#")
        now = _to_utc(now_dt) or now_utc()
        mode_u = (exec_mode or "MONITOR").strip().upper()

        # Find all combinations matching symbol (with or without '#' suffix)
        all_combos = db.query(Combination).filter(
            Combination.symbol.in_([sym_u, base_u, f"{base_u}#"])
        ).all()
        if not all_combos:
            return []

        try:
            from backend.app.strategy_factory.strategy_wallet import sync_probation_wallet_lifecycles
            sync_probation_wallet_lifecycles(db, symbol=sym_u)
        except Exception as sync_err:
            logger.debug(f"Probation wallet lifecycle sync note for {sym_u}: {sync_err}")

        active_stages = {"SHADOW"} | set(ORDER_DISPATCH_STAGES)
        outcomes: List[Dict[str, Any]] = []

        for combo in all_combos:
            stage = get_combination_status(db, combo.id)
            if stage not in active_stages:
                continue

            # Order-dispatch stages strictly require AUTO mode; SHADOW is always log-only (never orders)
            if stage != "SHADOW" and mode_u != "AUTO":
                outcomes.append(
                    {
                        "combination_id": combo.id,
                        "strategy_id": combo.strategy_id,
                        "lifecycle_status": stage,
                        "status": f"SKIPPED_EXEC_MODE_{mode_u}",
                        "dispatched": False,
                    }
                )
                continue

            signal_tf = str(combo.signal_tf or "M15").strip().upper()
            df_raw = drop_forming_bar(timeframe_dfs.get(signal_tf), signal_tf, now)
            if df_raw is None or not isinstance(df_raw, pd.DataFrame) or len(df_raw) < 26:
                if stage == "PROBATION":
                    logger.info(
                        f"[PROBATION_EVAL] combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                        f"signal=NONE reason=INSUFFICIENT_BARS"
                    )
                continue

            # Resolve strategy (supports standard adapters, AI-invented DSL setups, and validated strategy_pack modules)
            try:
                if str(combo.strategy_id or "").startswith("ai_dsl_"):
                    strat = hydrate_invented_setup_adapter(db, combo.strategy_id)
                    if strat is None:
                        if stage == "PROBATION":
                            logger.info(
                                f"[PROBATION_EVAL] combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                                f"signal=NONE reason=STRATEGY_UNRESOLVED"
                            )
                        continue
                else:
                    try:
                        strat = get_strategy(combo.strategy_id)
                    except KeyError:
                        strat = _hydrate_strategy_pack_adapter(combo.strategy_id)
                        if strat is None:
                            if stage == "PROBATION":
                                logger.info(
                                    f"[PROBATION_EVAL] combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                                    f"signal=NONE reason=STRATEGY_UNRESOLVED"
                                )
                            continue
            except Exception as strat_err:
                if stage == "PROBATION":
                    logger.warning(
                        f"[PROBATION_EVAL] combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                        f"signal=ERROR reason={strat_err}"
                    )
                else:
                    logger.debug(f"Active combination #{combo.id} strategy resolve skipped: {strat_err}")
                continue

            try:
                strat_params = json.loads(combo.params_json or "{}") if combo.params_json else {}
                days_allowed = set(json.loads(combo.days_json or "[0,1,2,3,4]"))
                entry_dict = json.loads(combo.entry_rule_json or "{}") if combo.entry_rule_json else {}
                sl_dict = json.loads(combo.sl_rule_json or "{}") if combo.sl_rule_json else {}
                tp_dict = json.loads(combo.tp_rule_json or "{}") if combo.tp_rule_json else {}
                entry_cfg = EntryRuleConfig(
                    **{k: v for k, v in entry_dict.items() if k in EntryRuleConfig.__dataclass_fields__}
                )
                sl_cfg = SLRuleConfig(
                    **{k: v for k, v in sl_dict.items() if k in SLRuleConfig.__dataclass_fields__}
                )
                tp_cfg = TPRuleConfig(
                    **{k: v for k, v in tp_dict.items() if k in TPRuleConfig.__dataclass_fields__}
                )
                regime_cfg = json.loads(combo.regime_filter_json or "{}") if combo.regime_filter_json else {}
                exit_dict = json.loads(combo.exit_profile_json or "{}") if combo.exit_profile_json else {}
            except Exception as parse_err:
                logger.warning(f"Active combination #{combo.id} config parse skipped: {parse_err}")
                continue

            bars_df = df_raw.copy()
            if "time" not in bars_df.columns and "time_utc" in bars_df.columns:
                bars_df = bars_df.rename(columns={"time_utc": "time"})
            if "time" not in bars_df.columns:
                continue
            bars_df["time"] = pd.to_datetime(bars_df["time"], utc=True)
            bars_df = bars_df.sort_values("time").drop_duplicates(subset=["time"]).reset_index(drop=True)
            if len(bars_df) < 26:
                continue

            # Same window as the backtest worker: `lookback_win` past bars plus the bar that just closed
            lookback_win = max(
                65,
                int(strat_params.get("slow_ema", 50)) + 15,
                int(getattr(strat, "min_bars", 0) or 0),
            )
            closed_window = bars_df.iloc[-(lookback_win + 1):].reset_index(drop=True)
            bar_dt = _to_utc_dt(closed_window["time"].iloc[-1])

            # Per-bar dedupe so repeated scans on the same closed bar never double-log or double-send
            bar_key = f"{signal_tf}:{bar_dt.isoformat()}"
            if self._last_evaluated_bar_key.get(combo.id) == bar_key:
                continue

            _eval_tag = "[PROBATION_EVAL]" if stage == "PROBATION" else "[COMBO_EVAL]"

            # For SHADOW, also guard against duplicate rows across server restarts
            if stage == "SHADOW":
                dup_shadow = (
                    db.query(CombinationShadowSignal)
                    .filter(
                        CombinationShadowSignal.combination_id == combo.id,
                        CombinationShadowSignal.signal_time_utc == bar_dt.replace(tzinfo=None),
                    )
                    .first()
                )
                if dup_shadow is not None:
                    self._last_evaluated_bar_key[combo.id] = bar_key
                    continue

            # Day-of-week & session filters
            if days_allowed and bar_dt.weekday() not in days_allowed:
                self._last_evaluated_bar_key[combo.id] = bar_key
                logger.info(
                    f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                    f"bar={bar_dt.isoformat()} signal=NONE reason=DAY_NOT_ALLOWED(wd={bar_dt.weekday()})"
                )
                continue
            if not _session_matches(bar_dt, str(combo.session_window or "ALL")):
                self._last_evaluated_bar_key[combo.id] = bar_key
                logger.info(
                    f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                    f"bar={bar_dt.isoformat()} signal=NONE reason=OUTSIDE_SESSION({combo.session_window})"
                )
                continue

            # Strictly causal ATR / volatility percentile / regime computation
            atr_series = calc_atr(closed_window, period=14).bfill().fillna(0.0).to_numpy(dtype=float)
            cur_atr = float(atr_series[-1]) if len(atr_series) else float(m15_atr_14 or 0.0)
            if cur_atr <= 0:
                cur_atr = float(m15_atr_14 or 0.0)
            if len(atr_series) >= 5:
                vol_pct = float(np.mean(atr_series[-100:] <= cur_atr) * 100.0)  # 100 bars, as in the backtest
            else:
                vol_pct = 50.0
            if vol_pct < float(regime_cfg.get("vol_pct_min", 0.0)) or vol_pct > float(regime_cfg.get("vol_pct_max", 100.0)):
                self._last_evaluated_bar_key[combo.id] = bar_key
                logger.info(
                    f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                    f"bar={bar_dt.isoformat()} signal=NONE reason=VOL_PCT_FILTER({vol_pct:.1f}%)"
                )
                continue

            closes = closed_window["close"].astype(float)
            ema_fast_v = float(calc_ema(closes, 20).iloc[-1])
            ema_slow_v = float(calc_ema(closes, 50).iloc[-1])
            ema_gap_atr = abs(ema_fast_v - ema_slow_v) / max(1e-9, cur_atr)
            cur_regime = "TREND" if ema_gap_atr >= 0.75 else "RANGE"
            req_regime = str(regime_cfg.get("regime", "ANY")).upper()
            if req_regime in ("TREND", "RANGE") and cur_regime != req_regime:
                self._last_evaluated_bar_key[combo.id] = bar_key
                logger.info(
                    f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                    f"bar={bar_dt.isoformat()} signal=NONE reason=REGIME_MISMATCH({cur_regime}!={req_regime})"
                )
                continue

            # Compute closed-bar HTF bias from timeframe_dfs or fallback to packet htf_bias_consensus
            htf_filter = str(combo.htf_filter or "NONE").upper()
            htf_bias = str(htf_bias_consensus or "NEUTRAL").upper()
            if htf_filter in ("H1", "H4", "CONSENSUS"):
                tfs_check = ["H1"] if htf_filter == "H1" else (["H4"] if htf_filter == "H4" else ["H1", "H4"])
                votes: List[str] = []
                for htf_name in tfs_check:
                    hdf = drop_forming_bar(timeframe_dfs.get(htf_name), htf_name, now)
                    if hdf is not None and isinstance(hdf, pd.DataFrame) and len(hdf) >= 25:
                        h_closes = hdf["close"].astype(float)
                        hf = float(calc_ema(h_closes, 20).iloc[-1])
                        hs = float(calc_ema(h_closes, 50).iloc[-1])
                        if hf > hs:
                            votes.append("BULLISH")
                        elif hf < hs:
                            votes.append("BEARISH")
                if votes:
                    if all(v == "BULLISH" for v in votes):
                        htf_bias = "BULLISH"
                    elif all(v == "BEARISH" for v in votes):
                        htf_bias = "BEARISH"
                    else:
                        htf_bias = "NEUTRAL"

            features_i = {
                "symbol": sym_u,
                # The backtest measures its minimum stop with the signal timeframe's ATR, so live does too
                "m15_atr_14": cur_atr,
                "atr_14_by_tf": {signal_tf: cur_atr},
                "atr_percentile_100": vol_pct,
                "regime": cur_regime,
                "htf_bias_consensus": htf_bias,
                "session_tag": infer_session_tag(bar_dt),
                "day_of_week": bar_dt.weekday(),
                "spread_points": int(spread_points or 20),
            }

            try:
                sig = strat.signal(features_i, {signal_tf: closed_window}, strat_params)
            except Exception as sig_err:
                self._last_evaluated_bar_key[combo.id] = bar_key
                logger.warning(
                    f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                    f"bar={bar_dt.isoformat()} signal=ERROR reason={sig_err}"
                )
                continue
            if sig is None:
                self._last_evaluated_bar_key[combo.id] = bar_key
                logger.info(
                    f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                    f"bar={bar_dt.isoformat()} signal=NONE reason=NO_SETUP_ON_BAR"
                )
                continue

            if htf_filter != "NONE" and htf_bias != "NEUTRAL":
                if sig.direction.upper() == "BUY" and htf_bias == "BEARISH":
                    self._last_evaluated_bar_key[combo.id] = bar_key
                    logger.info(
                        f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                        f"bar={bar_dt.isoformat()} signal=BUY_BLOCKED reason=HTF_BEARISH"
                    )
                    continue
                if sig.direction.upper() == "SELL" and htf_bias == "BULLISH":
                    self._last_evaluated_bar_key[combo.id] = bar_key
                    logger.info(
                        f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                        f"bar={bar_dt.isoformat()} signal=SELL_BLOCKED reason=HTF_BULLISH"
                    )
                    continue

            plan = build_parameterised_trade_plan(
                signal=sig,
                bars_by_tf={signal_tf: closed_window},
                features=features_i,
                symbol=sym_u,
                entry_cfg=entry_cfg,
                sl_cfg=sl_cfg,
                tp_cfg=tp_cfg,
            )
            if not plan.get("valid"):
                self._last_evaluated_bar_key[combo.id] = bar_key
                logger.info(
                    f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                    f"bar={bar_dt.isoformat()} signal={sig.direction.upper()}_INVALID reason={plan.get('reason', 'INVALID_PLAN')}"
                )
                continue

            logger.info(
                f"{_eval_tag} combo=#{combo.id} ({combo.strategy_id}) {sym_u} {signal_tf} "
                f"bar={bar_dt.isoformat()} signal={sig.direction.upper()} "
                f"entry={plan.get('entry_price')} sl={plan.get('sl')} tp1={plan.get('tp1')}"
            )

            # Mark bar evaluated before dispatch so a single closed bar only dispatches once
            self._last_evaluated_bar_key[combo.id] = bar_key

            combo_mode = str(getattr(sig, "mode", None) or ("SWING" if signal_tf in ("H1", "H4", "D1") else "SCALP")).upper()

            # Order-dispatch stages go through the same StrategyArbiter as Gemini/sandbox signals
            # (scalp/swing direction policy + opposite-direction conflict resolution).
            if stage != "SHADOW":
                arb_ok, arb_reason, arb_dict = self._arbitrate_factory_signal(
                    db,
                    symbol=sym_u,
                    combo=combo,
                    stage=stage,
                    mode=combo_mode,
                    plan=plan,
                    signal_tf=signal_tf,
                    bar_dt=bar_dt,
                    htf_bias=htf_bias,
                    now=now,
                )
                if not arb_ok:
                    outcomes.append(
                        {
                            "combination_id": combo.id,
                            "strategy_id": combo.strategy_id,
                            "signal_tf": signal_tf,
                            "direction": str(plan["direction"]).upper(),
                            "lifecycle_status": stage,
                            "status": "ARBITER_WAIT",
                            "dispatched": False,
                            "reason": arb_reason,
                            "arbiter": arb_dict,
                        }
                    )
                    continue

            res = await self.dispatch_combination_signal(
                db=db,
                combination_id=combo.id,
                symbol=sym_u,
                direction=str(plan["direction"]).upper(),
                entry_price=float(plan["entry_price"]),
                sl=float(plan["sl"]),
                tp1=float(plan["tp1"]),
                tp2=float(plan["tp2"]),
                mode=combo_mode,
                spread_points=int(spread_points or 20),
                htf_bias_consensus=htf_bias,
                m15_atr_14=float(m15_atr_14 or cur_atr),
                reason=f"[{combo.strategy_id} {signal_tf}] {getattr(sig, 'reason', '') or 'Factory signal'}",
                now_dt=bar_dt if stage == "SHADOW" else now,
                targets=list(plan.get("targets") or []),
                exit_profile=exit_dict,
                signal_tf=signal_tf,
            )
            outcomes.append(
                {
                    "combination_id": combo.id,
                    "strategy_id": combo.strategy_id,
                    "signal_tf": signal_tf,
                    "direction": str(plan["direction"]).upper(),
                    **res,
                }
            )

        return outcomes


def _hydrate_strategy_pack_adapter(strategy_id: str):
    """Load a validated `strategy_pack/validated/<strategy_id>.py` module into a Signal-emitting adapter."""
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace

    sid = str(strategy_id or "").strip()
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        return None
    root = Path(__file__).resolve().parents[3]
    mod_path = root / "strategy_pack" / "validated" / f"{sid}.py"
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(f"strategy_pack_{sid}", str(mod_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    import numpy as np
    import pandas as pd
    mod.pd = pd
    mod.np = np
    spec.loader.exec_module(mod)
    eval_fn = getattr(mod, "evaluate", None)
    default_params = dict(getattr(mod, "DEFAULT_PARAMS", {}) or {})
    if not callable(eval_fn):
        return None

    class _PackAdapter:
        id = sid
        name = sid
        params_schema = {}

        def signal(self, features, bars=None, params=None):
            from backend.app.execution.strategy_protocol import Signal

            # Live loop calls signal(features, bars_by_tf, params). Older callers pass a DataFrame.
            df = None
            if isinstance(bars, dict):
                df = next((v for v in bars.values() if v is not None and len(v) > 0), None)
            elif bars is not None and hasattr(bars, "columns"):
                df = bars
            elif hasattr(features, "columns"):
                df = features
                if isinstance(bars, dict):
                    params = bars
            if df is None or "close" not in getattr(df, "columns", []):
                return None
            merged = {**default_params, **(params or {})}
            res = eval_fn(df, merged)
            if not isinstance(res, dict):
                return None
            direction = str(res.get("signal") or res.get("direction") or "").upper()
            if direction not in ("BUY", "SELL"):
                return None
            entry = float(res.get("entry") or df["close"].iloc[-1])
            sl = float(res.get("sl") or 0.0)
            return Signal(
                direction=direction,
                entry_type=str(res.get("entry_type") or "MARKET").upper(),
                entry_price=entry,
                invalidation_price=sl,
                reason=str(res.get("reason") or sid),
                archetype="STRATEGY_PACK",
                mode=str(res.get("mode") or "SCALP").upper(),
                strategy_id=sid,
                metadata={"tp1": res.get("tp1"), "tp2": res.get("tp2")},
            )

    return _PackAdapter()


promotion_manager = PromotionManager()
