"""Learned Rule Lifecycle Manager & Safety Rails (AIBrain V4 Phase 3.5).

Lifecycle:
  CANDIDATE -> SHADOW -> LIVE -> DEPRECATED
  (Manual overrides: LOCKED prevents auto-demotion; RETIRED permanently disables.)

Rules & Safety Rails:
1. SHADOW rules are evaluated and logged on every setup (never blocking!).
   Auto-promoted to LIVE ONLY after >= `min_shadow_occurrences` (default 20) resolved
   counterfactuals confirm positive benefit (bootstrap 95% CI lower bound > 0 on
   avoided-loss R = `-would_have_r`).
2. LIVE rules are re-scored on a rolling window with exponential decay; auto-demoted
   to DEPRECATED if benefit CI crosses <= 0 (unless status == LOCKED).
3. Max LIVE rules per pair (default 8).
4. Over-filtering rail: if > `max_block_rate_pct` (default 60%) of the last 100 setups
   for a pair were blocked, log a WARNING `SystemHealthEvent` ("over-filtering") and
   automatically revert the newest LIVE rule for that pair back to SHADOW.
5. Contradiction detector: detects contradictory LIVE rules on the same `(symbol, mode)`,
   sets `contradicts_rule_code`, and logs an alert.
"""

from __future__ import annotations

from decimal import Decimal
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from sqlalchemy.orm import Session

from backend.app.ai_brain.rule_engine import rule_engine
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import AppSettings, LearnedPairRule, SystemHealthEvent, TradeFeature

logger = logging.getLogger(__name__)

VALID_LIFECYCLE_STATUSES = ("CANDIDATE", "SHADOW", "LIVE", "DEPRECATED", "LOCKED", "RETIRED")


def evaluate_shadow_rules(
    db: Session,
    symbol: str,
    mode: str,
    context: Dict[str, Any],
) -> List[str]:
    """Evaluate SHADOW rules against a pre-entry context WITHOUT blocking; return matched rule_codes."""
    base_sym = symbol.rstrip("#").upper()
    mode_u = (mode or "SCALP").upper()
    shadow_rules = db.query(LearnedPairRule).filter(LearnedPairRule.status == "SHADOW").all()
    matched: List[str] = []
    for r in shadow_rules:
        if r.symbol.rstrip("#").upper() not in (base_sym, "ALL"):
            continue
        if (r.mode or "").upper() not in (mode_u, "ALL", "BOTH"):
            continue
        try:
            cond = json.loads(r.condition_json) if r.condition_json else {}
        except Exception:
            continue
        if rule_engine.evaluate_condition(cond, context):
            matched.append(r.rule_code)
    return matched


def _weighted_bootstrap_mean_ci(
    values: np.ndarray,
    weights: Optional[np.ndarray],
    rng: np.random.Generator,
    n_boot: int = 400,
    alpha: float = 0.05,
) -> Tuple[float, float, float]:
    n = len(values)
    if n < 3:
        m = float(np.mean(values)) if n > 0 else 0.0
        return round(m, 4), round(m - 1.0, 4), round(m + 1.0, 4)
    w = weights if (weights is not None and len(weights) == n and float(np.sum(weights)) > 0) else np.ones(n, dtype=float)
    p = w / np.sum(w)
    obs = float(np.sum(values * p))
    idx = rng.choice(n, size=(n_boot, n), replace=True, p=p)
    means = np.mean(values[idx], axis=1)
    lo = float(np.quantile(means, alpha / 2.0))
    hi = float(np.quantile(means, 1.0 - alpha / 2.0))
    return round(obs, 4), round(lo, 4), round(hi, 4)


def _conditions_contradict(c1: Dict[str, Any], c2: Dict[str, Any]) -> bool:
    """Detect direct domain contradictions between two structured single-field conditions."""
    if not isinstance(c1, dict) or not isinstance(c2, dict):
        return False
    if "field" not in c1 or "field" not in c2:
        return False
    if c1.get("field") != c2.get("field"):
        return False
    op1, v1 = c1.get("op"), c1.get("value")
    op2, v2 = c2.get("op"), c2.get("value")

    # Direct complement: field == X and field != X (covers 100% of domain -> blanket block)
    if {op1, op2} == {"==", "!="} and str(v1).upper() == str(v2).upper():
        return True
    # Numeric domain-covering overlap: field > a and field < b where a <= b (or >= and <=)
    try:
        f1, f2 = float(v1), float(v2)
        if op1 in (">", ">=") and op2 in ("<", "<=") and f1 <= f2:
            return True
        if op2 in (">", ">=") and op1 in ("<", "<=") and f2 <= f1:
            return True
    except (TypeError, ValueError):
        pass
    return False


def detect_live_rule_contradictions(db: Session) -> List[Dict[str, Any]]:
    """Detect and flag any contradicting LIVE/LOCKED rules on the same (symbol, mode)."""
    active = (
        db.query(LearnedPairRule)
        .filter(LearnedPairRule.status.in_(["LIVE", "LOCKED"]))
        .order_by(LearnedPairRule.id.asc())
        .all()
    )
    for r in active:
        r.contradicts_rule_code = None

    contradictions: List[Dict[str, Any]] = []
    for i in range(len(active)):
        r1 = active[i]
        try:
            c1 = json.loads(r1.condition_json)
        except Exception:
            continue
        for j in range(i + 1, len(active)):
            r2 = active[j]
            if r1.symbol.rstrip("#").upper() != r2.symbol.rstrip("#").upper():
                continue
            if (r1.mode or "").upper() != (r2.mode or "").upper():
                continue
            try:
                c2 = json.loads(r2.condition_json)
            except Exception:
                continue
            if _conditions_contradict(c1, c2):
                r1.contradicts_rule_code = r2.rule_code
                r2.contradicts_rule_code = r1.rule_code
                contradictions.append({
                    "symbol": r1.symbol,
                    "mode": r1.mode,
                    "rule_a": r1.rule_code,
                    "rule_b": r2.rule_code,
                    "reason": f"Contradictory LIVE rules on {r1.symbol} ({r1.mode}): {c1} vs {c2}",
                })
    if contradictions:
        db.flush()
    return contradictions


def _collect_rule_counterfactual_benefits(db: Session, rule: LearnedPairRule, window: int = 100) -> List[float]:
    """
    Collect resolved benefit R values for a rule:
    For each setup matched by this rule (either via `shadow_rule_hits_json` or `blocked_by_rule_code`):
    - If setup was TAKEN and closed: benefit of blocking it would be `-realized_r`.
    - If setup was BLOCKED and counterfactual resolved: benefit of blocking it is `-would_have_r`.
    Positive benefit means the rule avoided losses; negative means it blocked winners!
    """
    base_sym = rule.symbol.rstrip("#").upper()
    rows = (
        db.query(TradeFeature)
        .filter(
            (TradeFeature.symbol == rule.symbol)
            | (TradeFeature.symbol == base_sym)
            | (TradeFeature.symbol == f"{base_sym}#")
        )
        .order_by(TradeFeature.entry_time_utc.desc())
        .limit(window * 4)
        .all()
    )
    benefits: List[float] = []
    for row in rows:
        matched = row.blocked_by_rule_code == rule.rule_code
        if not matched and row.shadow_rule_hits_json:
            try:
                hits = json.loads(row.shadow_rule_hits_json)
                if isinstance(hits, list) and rule.rule_code in hits:
                    matched = True
            except Exception:
                pass
        if not matched:
            continue

        if row.status == "BLOCKED" and row.would_have_r is not None:
            benefits.append(-float(row.would_have_r))
        elif row.status == "TAKEN" and row.realized_r is not None:
            benefits.append(-float(row.realized_r))
        if len(benefits) >= window:
            break
    # Reverse to chronological order (oldest -> newest) for exponential decay weighting
    benefits.reverse()
    return benefits


def run_lifecycle_transitions(
    db: Session,
    *,
    min_shadow_occurrences: int = 20,
    max_live_rules_per_pair: Optional[int] = None,
    max_block_rate_pct: Optional[float] = None,
    decay_half_life: float = 30.0,
    seed: int = 42,
) -> Dict[str, Any]:
    """
    Execute deterministic lifecycle state transitions & safety rails:
    1. SHADOW -> LIVE if shadow_occurrences >= min_shadow_occurrences & benefit 95% CI low > 0
       (respecting max_live_rules_per_pair).
    2. LIVE -> DEPRECATED if rolling decayed benefit 95% CI high <= 0 (or low <= 0 with >= min_shadow_occurrences).
       Manual LOCKED rules are preserved.
    3. Over-filtering rail: if > max_block_rate_pct of last 100 setups for a pair are blocked,
       log WARNING alert and revert newest LIVE rule on that pair to SHADOW.
    4. Contradiction detector across LIVE rules.
    """
    rng = np.random.default_rng(int(seed))
    now = now_utc()
    st = db.query(AppSettings).filter_by(id=1).first()
    max_live = int(
        max_live_rules_per_pair
        if max_live_rules_per_pair is not None
        else (getattr(st, "max_live_rules_per_pair", 8) or 8)
    )
    max_block_pct = float(
        max_block_rate_pct
        if max_block_rate_pct is not None
        else (getattr(st, "max_block_rate_pct", 60.0) or 60.0)
    )

    promoted_to_live: List[Dict[str, Any]] = []
    demoted: List[Dict[str, Any]] = []
    over_filtering_alerts: List[Dict[str, Any]] = []

    # Count active LIVE rules per normalized symbol
    live_counts: Dict[str, int] = {}
    for lr in db.query(LearnedPairRule).filter(LearnedPairRule.status.in_(["LIVE", "LOCKED"])).all():
        sym_k = lr.symbol.rstrip("#").upper()
        live_counts[sym_k] = live_counts.get(sym_k, 0) + 1

    # 1. Evaluate SHADOW rules for promotion to LIVE
    shadow_rules = (
        db.query(LearnedPairRule)
        .filter(LearnedPairRule.status == "SHADOW")
        .order_by(LearnedPairRule.created_at_utc.asc())
        .all()
    )
    for r in shadow_rules:
        benefits = _collect_rule_counterfactual_benefits(db, r, window=100)
        r.shadow_occurrences = len(benefits)
        r.last_scored_at_utc = now
        if len(benefits) > 0:
            arr = np.array(benefits, dtype=float)
            mean_b, ci_lo, ci_hi = _weighted_bootstrap_mean_ci(arr, weights=None, rng=rng)
            r.shadow_benefit_r = Decimal(str(round(float(np.sum(arr)), 2)))
            r.shadow_ci_low = Decimal(str(round(ci_lo, 4)))
            r.shadow_ci_high = Decimal(str(round(ci_hi, 4)))
            sym_k = r.symbol.rstrip("#").upper()
            if (
                len(benefits) >= min_shadow_occurrences
                and ci_lo > 0.0
                and live_counts.get(sym_k, 0) < max_live
            ):
                r.status = "LIVE"
                live_counts[sym_k] = live_counts.get(sym_k, 0) + 1
                promoted_to_live.append({
                    "rule_code": r.rule_code,
                    "symbol": r.symbol,
                    "shadow_occurrences": len(benefits),
                    "mean_benefit_r": mean_b,
                    "ci_low": ci_lo,
                    "ci_high": ci_hi,
                })

    # 2. Re-score LIVE rules on rolling window with exponential decay
    live_rules = (
        db.query(LearnedPairRule)
        .filter(LearnedPairRule.status == "LIVE")
        .order_by(LearnedPairRule.created_at_utc.desc())
        .all()
    )
    for r in live_rules:
        benefits = _collect_rule_counterfactual_benefits(db, r, window=100)
        if len(benefits) >= min_shadow_occurrences:
            arr = np.array(benefits, dtype=float)
            ages = np.arange(len(arr) - 1, -1, -1, dtype=float)
            weights = np.power(0.5, ages / max(1.0, float(decay_half_life)))
            mean_b, ci_lo, ci_hi = _weighted_bootstrap_mean_ci(arr, weights=weights, rng=rng)
            r.shadow_occurrences = len(benefits)
            r.shadow_benefit_r = Decimal(str(round(float(np.sum(arr)), 2)))
            r.shadow_ci_low = Decimal(str(round(ci_lo, 4)))
            r.shadow_ci_high = Decimal(str(round(ci_hi, 4)))
            r.last_scored_at_utc = now
            # Auto-demote if decayed benefit CI crosses zero
            if ci_lo <= 0.0:
                r.status = "DEPRECATED"
                demoted.append({
                    "rule_code": r.rule_code,
                    "symbol": r.symbol,
                    "reason": f"Rolling decayed benefit CI crossed zero ([{ci_lo:+.3f}, {ci_hi:+.3f}], mean={mean_b:+.3f}R)",
                })

    db.flush()

    # 3. Over-filtering rail: check block rate over last 100 setups per symbol
    # Only real (non-backtest) setups count, and only blocks caused by a learned rule: a spread or session gate
    # blocking a setup says nothing about whether a learned rule over-filters.
    live_rows = TradeFeature.source != "BACKTEST"
    distinct_syms = [row[0] for row in db.query(TradeFeature.symbol).filter(live_rows).distinct().all()]
    for sym in distinct_syms:
        recent_100 = (
            db.query(TradeFeature)
            .filter(TradeFeature.symbol == sym, live_rows)
            .order_by(TradeFeature.entry_time_utc.desc())
            .limit(100)
            .all()
        )
        if len(recent_100) < 10:
            continue
        blocked_n = sum(1 for row in recent_100 if row.status == "BLOCKED" and row.blocked_by_rule_code)
        block_rate = (blocked_n / len(recent_100)) * 100.0
        if block_rate > max_block_pct:
            # Revert newest LIVE rule on this pair back to SHADOW
            newest_live = (
                db.query(LearnedPairRule)
                .filter(LearnedPairRule.symbol == sym, LearnedPairRule.status == "LIVE")
                .order_by(LearnedPairRule.created_at_utc.desc(), LearnedPairRule.id.desc())
                .first()
            )
            reverted_code = None
            if newest_live is not None:
                newest_live.status = "SHADOW"
                reverted_code = newest_live.rule_code

            alert_info = {
                "symbol": sym,
                "block_rate_pct": round(block_rate, 2),
                "max_block_rate_pct": max_block_pct,
                "sample_size": len(recent_100),
                "reverted_rule_code": reverted_code,
                "alert": "over-filtering",
            }
            over_filtering_alerts.append(alert_info)
            db.add(
                SystemHealthEvent(
                    event_time_utc=now,
                    component="LEARNING_ENGINE",
                    severity="WARNING",
                    title=f"Over-filtering alert on {sym} ({block_rate:.1f}% > {max_block_pct:.0f}%)",
                    details_json=json.dumps(alert_info),
                )
            )

    # 4. Contradiction detector across remaining LIVE/LOCKED rules
    contradictions = detect_live_rule_contradictions(db)
    for c in contradictions:
        db.add(
            SystemHealthEvent(
                event_time_utc=now,
                component="LEARNING_ENGINE",
                severity="WARNING",
                title=f"Contradictory LIVE rules on {c['symbol']}",
                details_json=json.dumps(c),
            )
        )

    db.commit()
    return {
        "promoted_to_live": promoted_to_live,
        "demoted": demoted,
        "over_filtering_alerts": over_filtering_alerts,
        "contradictions": contradictions,
    }
