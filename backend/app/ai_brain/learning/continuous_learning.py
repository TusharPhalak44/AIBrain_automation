"""Continuous Learning Loop: Drift Detection, Reduce-Only Risk, Weekly Re-Validation & Rollback (V5 Phase 6).

Plan Section 8 + User Hard Rules:
  1. Nightly `live_performance` rollup per combination (rolling 30 & 90 trade expectancy + 95% CI).
  2. Three-pronged drift detection:
       - OOS CI drift (`live_expectancy_r < oos_ci_low`)
       - Page-Hinkley change-point test on per-trade R (`page_hinkley_drift`)
       - Feature distribution shift via Population Stability Index (`PSI > 0.25`)
  3. Reduce-only adaptive risk: `clamp(live_ci_low / oos_expectancy, 0, 1)` capped strictly
     at the combination's approved stage cap (NEVER raises risk!).
  4. Weekly deep run:
       - Mined rules (`pattern_miner`) & LLM hypotheses (`hypothesis_advisor`) are checked against
         the reduce/filter-only rail and the 60% over-filtering rail.
       - Expanding-window parameter re-optimization adopts new params ONLY if they beat current
         OOS expectancy by MORE than the current CI width (`new_oos - cur_oos > ci_width`).
       - NEVER hot-swaps params on a live combination: ALWAYS creates a BRAND-NEW `Combination`
         validated through Module C `StrategyFactory` (inheriting the physical `HoldoutVault` lock
         and cumulative family trial count) and capped at `BACKTEST_PASSED` so it must re-earn
         `SHADOW` (2 weeks + 30 signals) -> `DEMO` (30 trades) -> manual approval.
       - Max N changes per week guardrail (default 2).
       - Every applied change is versioned in `learning_version_snapshots` with 1-click rollback
         restoring the exact previous version.
       - Plain-language weekly Telegram report.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import math
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.core.risk_governor import clamp_adaptive_risk_multiplier
from backend.app.db.models import (
    Combination,
    CombinationLifecycle,
    FactoryRun,
    LearnedPairRule,
    LearningVersionSnapshot,
    LivePerformance,
    ParamSet,
    RiskGovernorState,
    SystemHealthEvent,
    TradeAutopsy,
    TradeFeature,
    TradeLedger,
)
from backend.app.strategy_factory.data_vault import HoldoutVault
from backend.app.strategy_factory.factory import (
    FACTORY_MAX_STATUS,
    FactoryValidationConfig,
    StrategyFactory,
)
from backend.app.strategy_factory.metrics import bootstrap_expectancy_ci
from backend.app.strategy_factory.promotion_manager import (
    PromotionManager,
    get_backtest_benchmark,
    get_combination_status,
    promotion_manager,
)
from backend.app.strategy_factory.search_space import CombinationSpec

logger = logging.getLogger(__name__)

DEFAULT_MAX_CHANGES_PER_WEEK = 2
PSI_DRIFT_THRESHOLD = 0.25
OVER_FILTER_MAX_BLOCK_RATE = 0.60

# Actions that a learned rule is strictly permitted to perform (filter or reduce risk ONLY)
ALLOWED_LEARNED_RULE_ACTIONS = {"BLOCK", "WAIT", "REDUCE_RISK"}
FORBIDDEN_RULE_KEYS = {"widen_sl", "remove_sl", "disable_sl", "increase_risk", "increase_size", "raise_lot"}

PSI_KEY_FEATURES = (
    "spread_pct_of_sl",
    "atr_percentile",
    "sl_atr_mult",
    "adr_used_pct",
)


def _to_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return now_utc()
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 1. Statistical Drift Detectors (Page-Hinkley + Population Stability Index)
# ---------------------------------------------------------------------------


def page_hinkley_drift(
    r_values: List[float],
    *,
    expected_mean: float,
    delta: float = 0.05,
    threshold: float = 4.0,
    min_samples: int = 10,
) -> Tuple[bool, float]:
    """One-sided Page-Hinkley change-point detector for sustained downward drift in per-trade R.

    Tests whether the realized sequence has shifted downward relative to `expected_mean`.
    Returns `(drifted, max_ph_statistic)`.
    """
    n = len(r_values)
    if n < min_samples:
        return False, 0.0

    m_t = 0.0
    min_m = 0.0
    max_ph = 0.0
    for r in r_values:
        # Positive increments when realized r falls below expected_mean - delta
        m_t += float(expected_mean) - float(r) - float(delta)
        if m_t < min_m:
            min_m = m_t
        ph = m_t - min_m
        if ph > max_ph:
            max_ph = ph

    return bool(max_ph > float(threshold)), round(max_ph, 4)


def compute_psi(
    baseline_values: List[float],
    recent_values: List[float],
    *,
    n_bins: int = 5,
    eps: float = 1e-4,
) -> float:
    """Compute Population Stability Index (PSI) between baseline and recent feature samples.

    PSI > 0.25 indicates significant distribution shift (Plan Section 8.3).
    """
    if len(baseline_values) < 10 or len(recent_values) < 10:
        return 0.0

    base = np.asarray(baseline_values, dtype=float)
    rec = np.asarray(recent_values, dtype=float)
    base = base[np.isfinite(base)]
    rec = rec[np.isfinite(rec)]
    if len(base) < 10 or len(rec) < 10:
        return 0.0

    quantiles = np.linspace(0.0, 1.0, int(n_bins) + 1)
    edges = np.quantile(base, quantiles)
    edges[0] = -np.inf
    edges[-1] = np.inf
    # Deduplicate identical edges when feature has discrete spikes
    edges = np.unique(edges)
    if len(edges) < 3:
        # Fallback to min/max uniform bins if baseline was nearly constant
        lo = min(float(np.min(base)), float(np.min(rec)))
        hi = max(float(np.max(base)), float(np.max(rec)))
        if hi <= lo:
            return 0.0
        edges = np.linspace(lo - 1e-6, hi + 1e-6, int(n_bins) + 1)

    base_counts, _ = np.histogram(base, bins=edges)
    rec_counts, _ = np.histogram(rec, bins=edges)
    base_pct = np.clip(base_counts / max(1, len(base)), eps, 1.0)
    rec_pct = np.clip(rec_counts / max(1, len(rec)), eps, 1.0)

    psi = float(np.sum((rec_pct - base_pct) * np.log(rec_pct / base_pct)))
    return round(max(0.0, psi), 4)


# ---------------------------------------------------------------------------
# 2. Reduce-Only Adaptive Risk Multiplier (NEVER Raises Above Stage Cap)
# ---------------------------------------------------------------------------


def compute_combination_adaptive_multiplier(
    *,
    live_ci_low: float,
    live_ci_high: float,
    oos_expectancy: float,
    trades_count: int,
    stage_status: str = "LIVE",
    min_trades: int = 10,
    probation_cap: float = 0.25,
) -> Tuple[float, str]:
    """Plan Section 8.4 reduce-only adaptive risk multiplier.

    Formula: `clamp(live_ci_low / oos_expectancy, 0, 1)`, strictly bounded above by the
    approved stage cap (`1.0` for DEMO/LIVE_SMALL/LIVE, `0.25` for PROBATION, `0.0` for
    non-trading stages). NEVER raises risk above the approved stage cap.
    """
    st = str(stage_status or "CANDIDATE").upper()
    if st in ("DEMO", "LIVE_SMALL", "LIVE"):
        stage_cap = 1.0
    elif st == "PROBATION":
        stage_cap = clamp_adaptive_risk_multiplier(probation_cap)
    else:
        return 0.0, f"STAGE_NON_TRADING:{st}"

    if trades_count < min_trades:
        return stage_cap, f"STAGE_CAP_HOLDING ({trades_count} < {min_trades} trades)"

    if live_ci_high < 0.0:
        return 0.0, "PAUSED_NEGATIVE_CI_UPPER"

    if oos_expectancy <= 0.0:
        return 0.0, "PAUSED_NON_POSITIVE_OOS_BENCHMARK"

    ratio = float(live_ci_low) / float(oos_expectancy)
    reduced = clamp_adaptive_risk_multiplier(ratio)
    final_mult = round(min(stage_cap, reduced), 4)
    label = "FULL_APPROVED_STAGE_CAP" if final_mult >= stage_cap else "ADAPTIVE_REDUCED"
    return final_mult, label


# ---------------------------------------------------------------------------
# 3. Nightly Combination Live Performance & Drift Detection
# ---------------------------------------------------------------------------


def _compute_feature_psi_for_symbol(
    db: Session,
    *,
    symbol: str,
    combination_id: Optional[int] = None,
) -> Dict[str, float]:
    """Compute PSI per key pre-entry feature comparing earlier baseline vs recent live features."""
    q = db.query(TradeFeature).filter(TradeFeature.symbol == symbol.upper())
    if combination_id is not None:
        combo_rows = q.filter(TradeFeature.combination_id == combination_id).order_by(TradeFeature.entry_time_utc.asc()).all()
        rows = combo_rows if len(combo_rows) >= 24 else q.order_by(TradeFeature.entry_time_utc.asc()).all()
    else:
        rows = q.order_by(TradeFeature.entry_time_utc.asc()).all()

    if len(rows) < 24:
        return {}

    mid = len(rows) // 2
    base_rows = rows[:mid]
    rec_rows = rows[mid:]
    out: Dict[str, float] = {}
    for feat in PSI_KEY_FEATURES:
        b_vals = [float(getattr(r, feat) or 0.0) for r in base_rows]
        r_vals = [float(getattr(r, feat) or 0.0) for r in rec_rows]
        out[feat] = compute_psi(b_vals, r_vals)
    return out


def update_live_performance_and_drift(
    db: Session,
    *,
    now_dt: Optional[datetime] = None,
    seed: int = 42,
    pm: Optional[PromotionManager] = None,
) -> Dict[str, Any]:
    """Nightly Module F step 2-4:
      - Updates `live_performance` per active combination (rolling 30 & 90 trade expectancy + CI).
      - Runs OOS CI drift, Page-Hinkley R drift, and feature PSI > 0.25 drift checks.
      - Computes reduce-only adaptive risk multiplier (strictly <= approved stage cap).
      - Triggers automatic `PROBATION`/`RETIRED` demotion via `PromotionManager` when breached.
    """
    now = _to_utc(now_dt)
    perf_date = now.strftime("%Y-%m-%d")
    promo = pm or promotion_manager

    active_statuses = {"DEMO", "LIVE_SMALL", "LIVE", "PROBATION"}
    combos = db.query(Combination).all()
    reports: List[Dict[str, Any]] = []
    drift_alerts: List[Dict[str, Any]] = []

    for c in combos:
        status = get_combination_status(db, c.id)
        if status not in active_statuses:
            continue

        bench = get_backtest_benchmark(db, c.id)
        oos_exp = bench["oos_expectancy_r"]
        oos_ci_low = bench["oos_ci_low"]

        closed = (
            db.query(TradeLedger)
            .filter(
                TradeLedger.combination_id == c.id,
                TradeLedger.status == "CLOSED",
                TradeLedger.r_multiple.isnot(None),
            )
            .order_by(TradeLedger.closed_at_utc.asc(), TradeLedger.id.asc())
            .all()
        )
        r_all = [float(t.r_multiple) for t in closed]
        usd_all = [float(t.net_pnl or 0.0) for t in closed]

        r_30 = r_all[-30:]
        r_90 = r_all[-90:]

        if r_30:
            exp_30, ci_lo_30, ci_hi_30 = bootstrap_expectancy_ci(np.array(r_30, dtype=float), n_boot=500, seed=seed)
        else:
            exp_30, ci_lo_30, ci_hi_30 = 0.0, 0.0, 0.0

        if r_90:
            exp_90, ci_lo_90, ci_hi_90 = bootstrap_expectancy_ci(np.array(r_90, dtype=float), n_boot=500, seed=seed)
        else:
            exp_90, ci_lo_90, ci_hi_90 = 0.0, 0.0, 0.0

        # 3-Pronged Drift Detection
        oos_ci_drifted = bool(len(r_30) >= 10 and bench["has_benchmark"] and exp_30 < oos_ci_low)
        ph_drifted, ph_stat = page_hinkley_drift(r_90, expected_mean=oos_exp)
        psi_map = _compute_feature_psi_for_symbol(db, symbol=c.symbol, combination_id=c.id)
        psi_breaches = {k: v for k, v in psi_map.items() if v > PSI_DRIFT_THRESHOLD}
        psi_drifted = len(psi_breaches) > 0
        drift_flag = bool(oos_ci_drifted or ph_drifted or psi_drifted)

        mult, mult_status = compute_combination_adaptive_multiplier(
            live_ci_low=ci_lo_30,
            live_ci_high=ci_hi_30,
            oos_expectancy=oos_exp,
            trades_count=len(r_30),
            stage_status=status,
        )

        # Upsert today's LivePerformance row
        lp = (
            db.query(LivePerformance)
            .filter(LivePerformance.combination_id == c.id, LivePerformance.perf_date == perf_date)
            .first()
        )
        net_r_tot = round(sum(r_all), 4)
        net_usd_tot = round(sum(usd_all), 2)
        if lp is None:
            lp = LivePerformance(
                combination_id=c.id,
                perf_date=perf_date,
                trades=len(r_all),
                net_r=Decimal(f"{net_r_tot:.4f}"),
                net_usd=Decimal(f"{net_usd_tot:.2f}"),
                rolling_expectancy_ci_low=Decimal(f"{ci_lo_30:.4f}"),
                drift_flag=drift_flag,
            )
            db.add(lp)
        else:
            lp.trades = len(r_all)
            lp.net_r = Decimal(f"{net_r_tot:.4f}")
            lp.net_usd = Decimal(f"{net_usd_tot:.2f}")
            lp.rolling_expectancy_ci_low = Decimal(f"{ci_lo_30:.4f}")
            lp.drift_flag = drift_flag

        rec = {
            "combination_id": c.id,
            "strategy_id": c.strategy_id,
            "symbol": c.symbol,
            "status": status,
            "total_trades": len(r_all),
            "rolling_30": {"trades": len(r_30), "expectancy_r": exp_30, "ci_low": ci_lo_30, "ci_high": ci_hi_30},
            "rolling_90": {"trades": len(r_90), "expectancy_r": exp_90, "ci_low": ci_lo_90, "ci_high": ci_hi_90},
            "oos_benchmark": {"expectancy_r": oos_exp, "ci_low": oos_ci_low},
            "drift_flag": drift_flag,
            "drift_details": {
                "oos_ci_drift": oos_ci_drifted,
                "page_hinkley_drift": ph_drifted,
                "page_hinkley_stat": ph_stat,
                "psi_drift": psi_drifted,
                "psi_by_feature": psi_map,
                "psi_breaches": psi_breaches,
            },
            "adaptive_risk_multiplier": mult,
            "adaptive_risk_status": mult_status,
        }
        reports.append(rec)
        if drift_flag:
            drift_alerts.append(rec)

    db.commit()

    # Run automatic demotion pass (PROBATION / RETIRED) — NEVER auto-promotes!
    demotion_summary = promo.auto_evaluate_lifecycle(db, now_dt=now)

    # Flag any LIVE learned rule that blocks winners more often than losers (counterfactual retirement candidates)
    rule_retirement_candidates = identify_harmful_learned_rules(db)

    return {
        "perf_date": perf_date,
        "combinations_monitored": len(reports),
        "drift_count": len(drift_alerts),
        "combinations": reports,
        "drift_alerts": drift_alerts,
        "auto_demotions": demotion_summary["demotions"],
        "rule_retirement_candidates": rule_retirement_candidates,
    }


def identify_harmful_learned_rules(db: Session, *, min_resolved_blocks: int = 10) -> List[Dict[str, Any]]:
    """Flag LIVE learned rules whose counterfactual replay shows missed winners > avoided losses."""
    live_rules = db.query(LearnedPairRule).filter(LearnedPairRule.status == "LIVE").all()
    candidates: List[Dict[str, Any]] = []
    for rule in live_rules:
        blocked = (
            db.query(TradeFeature)
            .filter(
                TradeFeature.status == "BLOCKED",
                TradeFeature.blocked_by_rule_code == rule.rule_code,
                TradeFeature.would_have_r.isnot(None),
            )
            .all()
        )
        if len(blocked) < min_resolved_blocks:
            continue
        avoided_loss_r = sum(abs(float(r.would_have_r)) for r in blocked if float(r.would_have_r) < 0)
        missed_win_r = sum(float(r.would_have_r) for r in blocked if float(r.would_have_r) > 0)
        if missed_win_r > avoided_loss_r:
            candidates.append(
                {
                    "rule_id": rule.id,
                    "rule_code": rule.rule_code,
                    "symbol": rule.symbol,
                    "resolved_blocks": len(blocked),
                    "avoided_loss_r": round(avoided_loss_r, 3),
                    "missed_win_r": round(missed_win_r, 3),
                    "net_benefit_r": round(avoided_loss_r - missed_win_r, 3),
                }
            )
    return candidates


# ---------------------------------------------------------------------------
# 4. Guardrails: Reduce/Filter-Only Rules, Over-Filtering, Max-2/Week, Rollback
# ---------------------------------------------------------------------------


def validate_rule_reduce_or_filter_only(
    condition: Dict[str, Any],
    action: Dict[str, Any],
    *,
    historical_block_rate: float = 0.0,
) -> Tuple[bool, str]:
    """Enforce Plan Section 8 guardrails:
      1. Learned rules can ONLY add filters or reduce risk (never widen/remove SL or raise size).
      2. Over-filtering rail: reject any rule blocking > 60% of historical trades.
    """
    decision = str((action or {}).get("decision", "BLOCK")).upper()
    if decision not in ALLOWED_LEARNED_RULE_ACTIONS:
        return False, f"FORBIDDEN_RULE_ACTION: '{decision}' is not in {sorted(ALLOWED_LEARNED_RULE_ACTIONS)}."

    # Check both condition and action for forbidden stop-widening or size-increasing keys
    combined_keys = {str(k).lower() for k in (action or {}).keys()} | {str(k).lower() for k in (condition or {}).keys()}
    bad_keys = combined_keys.intersection(FORBIDDEN_RULE_KEYS)
    if bad_keys:
        return False, f"FORBIDDEN_RULE_DIRECTIVE: {sorted(bad_keys)} (rules may never widen/remove SL or raise size)."

    if decision == "REDUCE_RISK":
        mult = float((action or {}).get("risk_multiplier", 0.5))
        if mult > 1.0 or mult < 0.0:
            return False, f"FORBIDDEN_RISK_MULTIPLIER: {mult} outside reduce-only [0.0, 1.0]."

    if float(historical_block_rate) > OVER_FILTER_MAX_BLOCK_RATE:
        return (
            False,
            f"OVER_FILTERING_RAIL: rule blocks {historical_block_rate * 100:.1f}% > {OVER_FILTER_MAX_BLOCK_RATE * 100:.0f}% cap.",
        )

    return True, "OK"


def count_weekly_applied_changes(db: Session, *, now_dt: Optional[datetime] = None) -> int:
    """Count non-rolled-back learning changes applied within the rolling last 7 days."""
    now = _to_utc(now_dt)
    week_ago = now - timedelta(days=7)
    return int(
        db.query(LearningVersionSnapshot.id)
        .filter(
            LearningVersionSnapshot.applied_at_utc >= week_ago,
            LearningVersionSnapshot.rolled_back_at_utc.is_(None),
        )
        .count()
    )


def _next_version_number(db: Session) -> int:
    cur_max = db.query(func.coalesce(func.max(LearningVersionSnapshot.version_number), 0)).scalar() or 0
    return int(cur_max) + 1


def record_learning_version_snapshot(
    db: Session,
    *,
    change_type: str,
    target_entity_type: str,
    target_entity_id: int,
    summary: str,
    previous_state: Dict[str, Any],
    new_state: Dict[str, Any],
    applied_by: str = "weekly_learning",
    now_dt: Optional[datetime] = None,
) -> LearningVersionSnapshot:
    snap = LearningVersionSnapshot(
        version_number=_next_version_number(db),
        change_type=change_type.upper(),
        target_entity_type=target_entity_type.upper(),
        target_entity_id=int(target_entity_id),
        summary=summary,
        previous_state_json=json.dumps(previous_state, sort_keys=True),
        new_state_json=json.dumps(new_state, sort_keys=True),
        applied_at_utc=_to_utc(now_dt),
        applied_by=applied_by,
    )
    db.add(snap)
    db.flush()
    return snap


def rollback_learning_version(
    db: Session,
    *,
    snapshot_id: int,
    rolled_back_by: str = "operator",
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """1-click rollback restoring the EXACT previous state captured in `LearningVersionSnapshot`."""
    now = _to_utc(now_dt)
    snap = db.query(LearningVersionSnapshot).filter(LearningVersionSnapshot.id == snapshot_id).first()
    if snap is None:
        raise ValueError(f"LearningVersionSnapshot #{snapshot_id} not found.")
    if snap.rolled_back_at_utc is not None:
        raise ValueError(f"Snapshot #{snapshot_id} was already rolled back at {snap.rolled_back_at_utc.isoformat()}.")

    prev_state = json.loads(snap.previous_state_json or "{}")
    entity_type = snap.target_entity_type.upper()
    entity_id = int(snap.target_entity_id)

    if entity_type == "LEARNED_RULE":
        rule = db.query(LearnedPairRule).filter(LearnedPairRule.id == entity_id).first()
        if rule is None:
            raise ValueError(f"LearnedPairRule #{entity_id} not found for rollback.")
        if "status" in prev_state:
            rule.status = str(prev_state["status"])
        if "condition_json" in prev_state and prev_state["condition_json"] is not None:
            rule.condition_json = str(prev_state["condition_json"])
        if "action_json" in prev_state and prev_state["action_json"] is not None:
            rule.action_json = str(prev_state["action_json"])
    elif entity_type == "PARAM_SET":
        ps = db.query(ParamSet).filter(ParamSet.id == entity_id).first()
        if ps is None:
            raise ValueError(f"ParamSet #{entity_id} not found for rollback.")
        ps.status = str(prev_state.get("target_previous_status", "REJECTED"))
        prior_id = prev_state.get("prior_approved_param_set_id")
        if prior_id is not None:
            prior_ps = db.query(ParamSet).filter(ParamSet.id == int(prior_id)).first()
            if prior_ps is not None:
                prior_ps.status = str(prev_state.get("prior_approved_status", "APPROVED"))
    elif entity_type == "COMBINATION":
        # Retire the newly proposed combination so it cannot be promoted/used, and restore base state if any
        db.add(
            CombinationLifecycle(
                combination_id=entity_id,
                status="RETIRED",
                status_since_utc=now,
                reason=f"1-click rollback of LearningVersionSnapshot v{snap.version_number} (#{snap.id}) by {rolled_back_by}",
                approved_by=rolled_back_by,
                approved_at_utc=now,
            )
        )
        base_cid = prev_state.get("base_combination_id")
        base_status = prev_state.get("base_combination_status")
        if base_cid is not None and base_status:
            cur_base_status = get_combination_status(db, int(base_cid))
            if cur_base_status != str(base_status).upper():
                db.add(
                    CombinationLifecycle(
                        combination_id=int(base_cid),
                        status=str(base_status).upper(),
                        status_since_utc=now,
                        reason=f"Restored by rollback of snapshot v{snap.version_number} (#{snap.id})",
                        approved_by=rolled_back_by,
                        approved_at_utc=now,
                    )
                )
    else:
        raise ValueError(f"Unsupported rollback target_entity_type '{entity_type}'.")

    snap.rolled_back_at_utc = now
    snap.rolled_back_by = rolled_back_by
    db.add(
        SystemHealthEvent(
            component="LEARNING_ROLLBACK",
            severity="INFO",
            title=f"ROLLED_BACK_VERSION_{snap.version_number}",
            details_json=json.dumps(
                {
                    "snapshot_id": snap.id,
                    "version_number": snap.version_number,
                    "target_entity_type": entity_type,
                    "target_entity_id": entity_id,
                    "restored_state": prev_state,
                    "rolled_back_by": rolled_back_by,
                }
            ),
            event_time_utc=now,
        )
    )
    db.commit()

    return {
        "snapshot_id": snap.id,
        "version_number": snap.version_number,
        "target_entity_type": entity_type,
        "target_entity_id": entity_id,
        "restored_state": prev_state,
        "rolled_back_by": rolled_back_by,
        "rolled_back_at_utc": now.isoformat(),
    }


# ---------------------------------------------------------------------------
# 5. Weekly Deep Learning Cycle (Module C Validation + New Combo + Max-2 Cap)
# ---------------------------------------------------------------------------


def _build_variant_combination_spec(
    base_combo: Combination,
    *,
    new_strategy_params: Optional[Dict[str, Any]] = None,
    extra_regime_filter: Optional[Dict[str, Any]] = None,
) -> CombinationSpec:
    """Create a BRAND-NEW CombinationSpec derived from `base_combo` without mutating `base_combo`."""
    params = json.loads(base_combo.params_json or "{}")
    if new_strategy_params:
        params.update(new_strategy_params)
    regime = json.loads(base_combo.regime_filter_json or "{}")
    if extra_regime_filter:
        regime.update(extra_regime_filter)
    return CombinationSpec(
        strategy_id=base_combo.strategy_id,
        strategy_params=params,
        symbol=base_combo.symbol,
        signal_tf=base_combo.signal_tf,
        trigger_tf=base_combo.trigger_tf,
        htf_filter=base_combo.htf_filter,
        session_window=base_combo.session_window,
        days_of_week=json.loads(base_combo.days_json or "[0,1,2,3,4]"),
        news_filter=json.loads(base_combo.news_filter_json or '{"enabled":true,"minutes":15}'),
        entry_rule=json.loads(base_combo.entry_rule_json or "{}"),
        sl_rule=json.loads(base_combo.sl_rule_json or "{}"),
        tp_rule=json.loads(base_combo.tp_rule_json or "{}"),
        exit_profile=json.loads(base_combo.exit_profile_json or "{}"),
        regime_filter=regime or {"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0},
    )


def run_weekly_learning_cycle(
    db: Session,
    *,
    vault: Optional[HoldoutVault] = None,
    base_combination_id: Optional[int] = None,
    candidate_param_variants: Optional[List[Dict[str, Any]]] = None,
    candidate_rule_proposals: Optional[List[Dict[str, Any]]] = None,
    factory_config: Optional[FactoryValidationConfig] = None,
    custom_strategies: Optional[Dict[str, Any]] = None,
    max_changes_per_week: int = DEFAULT_MAX_CHANGES_PER_WEEK,
    send_telegram: bool = False,
    now_dt: Optional[datetime] = None,
    equity_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Execute the Weekly Deep Learning Run (Plan Section 8, Steps 7-10):

      - Runs nightly live_performance & drift rollup + auto-demotion first.
      - Enforces max-N-changes/week guardrail (`max_changes_per_week`, default 2).
      - Retires harmful LIVE learned rules (blocks winners > avoided losses) with version snapshot.
      - Validates candidate param variants & mined rules/LLM hypotheses through Module C
        `StrategyFactory.run(...)`:
          * Physical HoldoutVault lock & cumulative family trial counts apply (trials NEVER reset!).
          * New params must beat current OOS expectancy by MORE than the current CI width.
          * NEVER hot-swaps params on the live combination: ALWAYS creates a BRAND-NEW
            `Combination` capped at `BACKTEST_PASSED` (must re-run SHADOW -> DEMO -> manual approval!).
      - Generates plain-language weekly report (and dispatches to Telegram when requested).
    """
    now = _to_utc(now_dt)
    nightly_res = update_live_performance_and_drift(db, now_dt=now)

    already_applied_this_week = count_weekly_applied_changes(db, now_dt=now)
    remaining_budget = max(0, int(max_changes_per_week) - already_applied_this_week)

    applied_snapshots: List[Dict[str, Any]] = []
    deferred_changes: List[Dict[str, Any]] = []
    rejected_proposals: List[Dict[str, Any]] = []
    factory_run_summary: Optional[Dict[str, Any]] = None

    # 1. Retire harmful LIVE rules (within weekly change budget)
    for harm in nightly_res["rule_retirement_candidates"]:
        if remaining_budget <= 0:
            deferred_changes.append({"kind": "RULE_RETIREMENT", "reason": "WEEKLY_CHANGE_CAP_REACHED", **harm})
            continue
        rule = db.query(LearnedPairRule).filter(LearnedPairRule.id == harm["rule_id"]).first()
        if rule is None or rule.status != "LIVE":
            continue
        prev = {"status": rule.status, "condition_json": rule.condition_json, "action_json": rule.action_json}
        rule.status = "DEPRECATED"
        snap = record_learning_version_snapshot(
            db,
            change_type="RULE_RETIREMENT",
            target_entity_type="LEARNED_RULE",
            target_entity_id=rule.id,
            summary=f"Retired harmful rule {rule.rule_code} (missed {harm['missed_win_r']}R > avoided {harm['avoided_loss_r']}R)",
            previous_state=prev,
            new_state={"status": "DEPRECATED"},
            now_dt=now,
        )
        remaining_budget -= 1
        applied_snapshots.append({"snapshot_id": snap.id, "version": snap.version_number, "summary": snap.summary})

    # 2. Validate candidate mined rules / LLM hypotheses against reduce/filter-only & 60% over-filtering rails
    valid_rule_filters: List[Dict[str, Any]] = []
    for prop in candidate_rule_proposals or []:
        cond = prop.get("condition") or {}
        action = prop.get("action") or {"decision": "BLOCK"}
        block_rate = float(prop.get("historical_block_rate", 0.0))
        ok_r, msg_r = validate_rule_reduce_or_filter_only(cond, action, historical_block_rate=block_rate)
        if not ok_r:
            rejected_proposals.append({"proposal": prop, "reason": msg_r})
            continue
        valid_rule_filters.append(prop)

    # 3. Validate candidate parameter variants / rule variants through Module C StrategyFactory
    #    NEVER hot-swaps live combination params — ALWAYS creates a brand-new BACKTEST_PASSED Combination!
    if vault is not None and base_combination_id is not None and (candidate_param_variants or valid_rule_filters):
        base_combo = db.query(Combination).filter(Combination.id == base_combination_id).first()
        if base_combo is not None:
            base_bench = get_backtest_benchmark(db, base_combo.id)
            cur_oos_exp = float(base_bench["oos_expectancy_r"])
            cur_ci_width = max(0.0, float(base_bench["oos_ci_high"]) - float(base_bench["oos_ci_low"]))
            base_status = get_combination_status(db, base_combo.id)

            new_specs: List[CombinationSpec] = []
            for p_var in candidate_param_variants or []:
                cand = _build_variant_combination_spec(base_combo, new_strategy_params=p_var)
                if cand.combo_hash != base_combo.combo_hash:
                    new_specs.append(cand)
            for r_prop in valid_rule_filters:
                cand = _build_variant_combination_spec(
                    base_combo,
                    extra_regime_filter={"learned_rule_filter": r_prop.get("condition")},
                )
                if cand.combo_hash != base_combo.combo_hash:
                    new_specs.append(cand)

            if new_specs:
                fac = StrategyFactory(
                    config=factory_config or FactoryValidationConfig(optuna_trials_per_top=0),
                    equity_dir=equity_dir,
                    custom_strategies=custom_strategies,
                )
                factory_run_summary = fac.run(
                    db,
                    vault=vault,
                    candidates=new_specs,
                    strategy_family=base_combo.strategy_id,  # Accumulates cumulative family trials!
                    use_optuna_refinement=False,
                )

                for passed in factory_run_summary["passed_combinations"]:
                    new_oos_exp = float(passed["wf_metrics"]["expectancy_r"])
                    improvement = new_oos_exp - cur_oos_exp
                    # Plan Section 8.9: adopt new variant ONLY if it beats current OOS by MORE than CI width
                    if base_bench["has_benchmark"] and improvement <= cur_ci_width:
                        rejected_proposals.append(
                            {
                                "combination_id": passed["combination_id"],
                                "reason": (
                                    f"OOS_IMPROVEMENT_BELOW_CI_WIDTH "
                                    f"(delta={improvement:+.4f}R <= ci_width={cur_ci_width:.4f}R)"
                                ),
                            }
                        )
                        # Retire the non-improving variant so it doesn't clutter the active pool
                        db.add(
                            CombinationLifecycle(
                                combination_id=passed["combination_id"],
                                status="REJECTED",
                                status_since_utc=now,
                                reason=(
                                    f"Weekly re-opt delta {improvement:+.4f}R did not exceed current OOS CI width "
                                    f"({cur_ci_width:.4f}R)."
                                ),
                            )
                        )
                        continue

                    if remaining_budget <= 0:
                        deferred_changes.append(
                            {
                                "kind": "NEW_COMBINATION",
                                "combination_id": passed["combination_id"],
                                "reason": "WEEKLY_CHANGE_CAP_REACHED",
                            }
                        )
                        # Keep combination capped at BACKTEST_PASSED or retire excess
                        continue

                    # Record versioned snapshot for 1-click rollback; status stays strictly BACKTEST_PASSED!
                    assert passed["status"] == FACTORY_MAX_STATUS
                    snap = record_learning_version_snapshot(
                        db,
                        change_type="NEW_COMBINATION",
                        target_entity_type="COMBINATION",
                        target_entity_id=passed["combination_id"],
                        summary=(
                            f"Weekly validated NEW combination #{passed['combination_id']} "
                            f"(from #{base_combo.id}, OOS delta {improvement:+.3f}R > CI width {cur_ci_width:.3f}R); "
                            f"capped at {FACTORY_MAX_STATUS} for SHADOW/DEMO re-qualification."
                        ),
                        previous_state={
                            "base_combination_id": base_combo.id,
                            "base_combination_hash": base_combo.combo_hash,
                            "base_combination_status": base_status,
                            "base_params_json": base_combo.params_json,
                        },
                        new_state={
                            "new_combination_id": passed["combination_id"],
                            "new_combo_hash": passed["combo_hash"],
                            "status": FACTORY_MAX_STATUS,
                        },
                        now_dt=now,
                    )
                    remaining_budget -= 1
                    applied_snapshots.append(
                        {
                            "snapshot_id": snap.id,
                            "version": snap.version_number,
                            "combination_id": passed["combination_id"],
                            "status": FACTORY_MAX_STATUS,
                            "summary": snap.summary,
                        }
                    )

    db.commit()

    report = generate_weekly_learning_report(
        db,
        nightly_summary=nightly_res,
        applied_snapshots=applied_snapshots,
        deferred_changes=deferred_changes,
        rejected_proposals=rejected_proposals,
        factory_run_summary=factory_run_summary,
        max_changes_per_week=max_changes_per_week,
        send_telegram=send_telegram,
        now_dt=now,
    )

    return {
        "run_at_utc": now.isoformat(),
        "nightly_summary": nightly_res,
        "weekly_changes_applied": applied_snapshots,
        "weekly_changes_deferred": deferred_changes,
        "rejected_proposals": rejected_proposals,
        "weekly_budget_used": count_weekly_applied_changes(db, now_dt=now),
        "weekly_budget_max": int(max_changes_per_week),
        "factory_run_summary": factory_run_summary,
        "report_text": report["report_text"],
        "telegram_dispatched": report["telegram_dispatched"],
    }


def generate_weekly_learning_report(
    db: Session,
    *,
    nightly_summary: Optional[Dict[str, Any]] = None,
    applied_snapshots: Optional[List[Dict[str, Any]]] = None,
    deferred_changes: Optional[List[Dict[str, Any]]] = None,
    rejected_proposals: Optional[List[Dict[str, Any]]] = None,
    factory_run_summary: Optional[Dict[str, Any]] = None,
    max_changes_per_week: int = DEFAULT_MAX_CHANGES_PER_WEEK,
    send_telegram: bool = False,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Generate plain-language weekly learning report for Telegram & API."""
    now = _to_utc(now_dt)
    nightly = nightly_summary or update_live_performance_and_drift(db, now_dt=now)
    applied = applied_snapshots or []
    deferred = deferred_changes or []
    rejected = rejected_proposals or []

    rg_rows = db.query(RiskGovernorState).all()
    rg_lines = []
    for rg in rg_rows:
        flags = []
        if rg.daily_halt_until_utc and _to_utc(rg.daily_halt_until_utc) > now:
            flags.append("DAILY_HALT")
        if rg.weekly_lock_ack_required:
            flags.append("WEEKLY_LOCK_ACK_REQ")
        if rg.monthly_review_required:
            flags.append("MONTHLY_REVIEW_REQ")
        rg_lines.append(f"{rg.account_type}: {' / '.join(flags) if flags else 'NORMAL'} (peak ${float(rg.peak_equity):.2f})")

    autopsy_top = (
        db.query(TradeAutopsy.mistake_category, func.count(TradeAutopsy.id))
        .filter(TradeAutopsy.created_at_utc >= now - timedelta(days=7))
        .group_by(TradeAutopsy.mistake_category)
        .order_by(desc(func.count(TradeAutopsy.id)))
        .limit(3)
        .all()
    )

    lines: List[str] = [
        f"AIBrain Weekly Learning Report ({now.strftime('%Y-%m-%d %H:%M UTC')})",
        "--------------------------------------------------",
        f"Active Combinations Monitored: {nightly['combinations_monitored']} | Drift Alerts: {nightly['drift_count']}",
        f"Weekly Changes Applied: {len(applied)} (7-day total: {count_weekly_applied_changes(db, now_dt=now)}/{max_changes_per_week}) | Deferred: {len(deferred)} | Rejected: {len(rejected)}",
    ]

    if applied:
        lines.append("\nApplied Changes (Versioned / 1-Click Rollback):")
        for a in applied:
            lines.append(f"  • v{a.get('version')} (#{a.get('snapshot_id')}): {a.get('summary')}")

    if nightly.get("auto_demotions"):
        lines.append("\nAutomatic Demotions:")
        for d in nightly["auto_demotions"]:
            lines.append(f"  • Combo #{d['combination_id']}: {d['from_status']} -> {d['to_status']} ({'; '.join(d['reasons'])})")

    if nightly.get("combinations"):
        lines.append("\nLive vs Expected OOS Performance:")
        for c in nightly["combinations"][:8]:
            r30 = c["rolling_30"]
            oos = c["oos_benchmark"]
            drift_lbl = "DRIFT" if c["drift_flag"] else "OK"
            lines.append(
                f"  • Combo #{c['combination_id']} ({c['symbol']} {c['status']}): "
                f"30t={r30['expectancy_r']:+.3f}R (CI [{r30['ci_low']:+.3f}, {r30['ci_high']:+.3f}]) "
                f"vs OOS={oos['expectancy_r']:+.3f}R | RiskMult={c['adaptive_risk_multiplier']:.2f}x | {drift_lbl}"
            )

    if autopsy_top:
        lines.append("\nTop 7-Day Forensic Loss Tags:")
        for tag, cnt in autopsy_top:
            lines.append(f"  • {tag}: {cnt}")

    lines.append("\nRiskGovernor State:")
    if rg_lines:
        for rl in rg_lines:
            lines.append(f"  • {rl}")
    else:
        lines.append("  • NORMAL (no breaches)")

    if factory_run_summary:
        lines.append(
            f"\nWeekly Factory Validation: Run #{factory_run_summary['run_id']} | "
            f"Trials={factory_run_summary['n_trials_this_run']} "
            f"(Cumulative={factory_run_summary['total_trials_cumulative']}) | "
            f"BACKTEST_PASSED={factory_run_summary['passed_count']}"
        )

    report_text = "\n".join(lines)
    tg_sent = False
    if send_telegram:
        try:
            from backend.app.ai_brain.telegram_notifier import telegram_notifier

            telegram_notifier.dispatch_fire_and_forget(
                html_message=f"<pre>{report_text}</pre>",
                category="SYSTEM",
                event_key=f"WEEKLY_LEARNING_REPORT:{now.strftime('%Y-%W')}",
                ttl_seconds=3600.0,
            )
            tg_sent = True
        except Exception as exc:
            logger.debug(f"Weekly Telegram report note: {exc}")

    return {"report_text": report_text, "telegram_dispatched": tg_sent, "generated_at_utc": now.isoformat()}
