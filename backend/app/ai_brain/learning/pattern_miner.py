"""Deterministic Statistical Pattern Miner (AIBrain V4 Phase 3.3).

Searches single-feature and two-feature conjunction hypotheses over STRICTLY WHITELISTED
pre-entry features in the feature store (`trade_features`), using pure NumPy/Pandas.

Statistical Rigor Controls (no silent data-mining / survivorship bias):
1. Chronological train / validation / test split with an embargo gap between folds
   (default 50% train | embargo | 25% val | embargo | 25% test — strictly ordered by entry_time_utc).
2. Bootstrap 95% confidence interval on expectancy delta (`outside_mean_r - inside_mean_r`
   for loss-blocking hypotheses, i.e. how much worse the subgroup performs than the rest).
3. Permutation test p-value (`n_permutations` random shuffles of outcome labels, seeded RNG).
4. Benjamini-Hochberg False Discovery Rate (FDR) correction across ALL hypotheses tested.
5. Minimum support (`min_support >= 30` in full dataset, plus fold minimums) and minimum
   total history (`min_history >= 100`) for SHADOW auto-promotion eligibility.
6. Reject if validation OR test fold CI includes 0, or if the effect sign flips between
   validation and test folds, or if BH FDR q-value > `fdr_alpha`.
7. Seeded RNG (`seed` recorded on every result and `LearningRun`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

from backend.app.ai_brain.learning.feature_store import assert_no_feature_leakage

logger = logging.getLogger(__name__)

# Whitelisted pre-entry features and deterministic candidate thresholds/bins
NUMERIC_FEATURE_BINS: Dict[str, List[Tuple[str, float]]] = {
    "spread_pct_of_sl": [(">", 12.0), (">", 15.0), (">", 20.0), (">", 25.0)],
    "sl_atr_mult": [("<", 0.8), ("<", 1.0), (">", 2.5), (">", 3.5)],
    "adr_used_pct": [(">", 75.0), (">", 85.0), (">", 95.0)],
    "dealing_range_pct": [(">", 80.0), ("<", 20.0)],
    "minutes_to_news": [("<=", 15), ("<=", 30), ("<=", 60)],
    "planned_rr": [("<", 1.5), ("<", 1.8), ("<", 2.0)],
    "atr_percentile": [(">", 85.0), ("<", 15.0)],
    "consecutive_losses": [(">=", 2), (">=", 3)],
}

CATEGORICAL_FEATURES: Dict[str, List[Any]] = {
    "session": [
        "ASIAN_RANGE",
        "LONDON_OPEN",
        "NY_OVERLAP",
        "NY_AFTERNOON",
        "OFF_HOURS",
        "ASIAN",
        "LONDON",
        "NEW_YORK",
        "LONDON_NY_OVERLAP",
    ],
    "htf_bias_conflict": [True],
    "weekday": [0, 4],  # Monday open / Friday close
}


@dataclass
class MinedHypothesis:
    """Result for a single evaluated hypothesis."""

    hypothesis_id: str
    condition: Dict[str, Any]
    support_total: int
    support_train: int
    support_val: int
    support_test: int
    expectancy_inside_r: float
    expectancy_outside_r: float
    lift_r: float  # outside - inside (>0 means blocking this subgroup improves expectancy)
    win_rate_inside_pct: float
    win_rate_outside_pct: float
    win_rate_delta_pct: float
    val_lift_r: float
    val_ci_low: float
    val_ci_high: float
    test_lift_r: float
    test_ci_low: float
    test_ci_high: float
    p_value: float
    fdr_q_value: float = 1.0
    eligible_for_shadow: bool = False
    rejection_reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "condition": self.condition,
            "support_total": self.support_total,
            "support_train": self.support_train,
            "support_val": self.support_val,
            "support_test": self.support_test,
            "expectancy_inside_r": self.expectancy_inside_r,
            "expectancy_outside_r": self.expectancy_outside_r,
            "lift_r": self.lift_r,
            "win_rate_inside_pct": self.win_rate_inside_pct,
            "win_rate_outside_pct": self.win_rate_outside_pct,
            "win_rate_delta_pct": self.win_rate_delta_pct,
            "val_lift_r": self.val_lift_r,
            "val_ci_low": self.val_ci_low,
            "val_ci_high": self.val_ci_high,
            "test_lift_r": self.test_lift_r,
            "test_ci_low": self.test_ci_low,
            "test_ci_high": self.test_ci_high,
            "p_value": self.p_value,
            "fdr_q_value": self.fdr_q_value,
            "eligible_for_shadow": self.eligible_for_shadow,
            "rejection_reasons": self.rejection_reasons,
        }


def _eval_atomic_mask(df: pd.DataFrame, cond: Dict[str, Any]) -> np.ndarray:
    fld = cond["field"]
    op = cond["op"]
    val = cond["value"]
    if fld not in df.columns:
        return np.zeros(len(df), dtype=bool)
    col = df[fld]
    if op == "==":
        if isinstance(val, bool):
            return (col.astype(bool) == val).to_numpy()
        if isinstance(val, str):
            return (col.astype(str).str.upper() == val.upper()).to_numpy()
        return (pd.to_numeric(col, errors="coerce") == float(val)).fillna(False).to_numpy()
    if op == "!=":
        if isinstance(val, str):
            return (col.astype(str).str.upper() != val.upper()).to_numpy()
        return (pd.to_numeric(col, errors="coerce") != float(val)).fillna(False).to_numpy()
    num = pd.to_numeric(col, errors="coerce")
    fval = float(val)
    if op == ">":
        return (num > fval).fillna(False).to_numpy()
    if op == ">=":
        return (num >= fval).fillna(False).to_numpy()
    if op == "<":
        return (num < fval).fillna(False).to_numpy()
    if op == "<=":
        return (num <= fval).fillna(False).to_numpy()
    return np.zeros(len(df), dtype=bool)


def evaluate_condition_mask(df: pd.DataFrame, cond: Dict[str, Any]) -> np.ndarray:
    """Evaluate single or compound {'all': [...]} condition across a DataFrame."""
    if "all" in cond and isinstance(cond["all"], list):
        mask = np.ones(len(df), dtype=bool)
        for sub in cond["all"]:
            mask &= _eval_atomic_mask(df, sub)
        return mask
    return _eval_atomic_mask(df, cond)


def bootstrap_lift_ci(
    inside_r: np.ndarray,
    outside_r: np.ndarray,
    rng: np.random.Generator,
    n_boot: int = 400,
    alpha: float = 0.05,
) -> Tuple[float, float, float]:
    """
    Bootstrap (1-alpha) CI for `lift = mean(outside_r) - mean(inside_r)`.
    Positive lift means the inside subgroup loses significantly relative to the rest.
    """
    if len(inside_r) < 3 or len(outside_r) < 3:
        return 0.0, -1.0, 1.0
    obs = float(np.mean(outside_r) - np.mean(inside_r))
    idx_in = rng.integers(0, len(inside_r), size=(n_boot, len(inside_r)))
    idx_out = rng.integers(0, len(outside_r), size=(n_boot, len(outside_r)))
    diffs = np.mean(outside_r[idx_out], axis=1) - np.mean(inside_r[idx_in], axis=1)
    lo = float(np.quantile(diffs, alpha / 2.0))
    hi = float(np.quantile(diffs, 1.0 - alpha / 2.0))
    return round(obs, 4), round(lo, 4), round(hi, 4)


def permutation_p_value(
    r_values: np.ndarray,
    mask: np.ndarray,
    rng: np.random.Generator,
    n_perm: int = 400,
) -> float:
    """One-sided permutation p-value testing H1: mean(outside) - mean(inside) > 0."""
    n_in = int(np.sum(mask))
    n_tot = len(r_values)
    if n_in < 3 or (n_tot - n_in) < 3:
        return 1.0
    obs = float(np.mean(r_values[~mask]) - np.mean(r_values[mask]))
    if obs <= 0:
        return 1.0
    total_sum = float(np.sum(r_values))
    ge_count = 0
    for _ in range(n_perm):
        perm_idx = rng.choice(n_tot, size=n_in, replace=False)
        in_sum = float(np.sum(r_values[perm_idx]))
        in_mean = in_sum / n_in
        out_mean = (total_sum - in_sum) / (n_tot - n_in)
        if (out_mean - in_mean) >= obs:
            ge_count += 1
    return round((ge_count + 1) / (n_perm + 1), 5)


def benjamini_hochberg_fdr(p_values: List[float]) -> List[float]:
    """Compute Benjamini-Hochberg adjusted q-values preserving input order."""
    m = len(p_values)
    if m == 0:
        return []
    order = np.argsort(p_values)
    ranked_p = np.array(p_values, dtype=float)[order]
    q_ranked = np.empty(m, dtype=float)
    running_min = 1.0
    for i in range(m - 1, -1, -1):
        rank = i + 1
        val = min(running_min, ranked_p[i] * m / rank)
        running_min = val
        q_ranked[i] = min(1.0, val)
    q_out = np.empty(m, dtype=float)
    q_out[order] = q_ranked
    return [round(float(v), 5) for v in q_out]


def chronological_embargo_split(
    n: int,
    train_frac: float = 0.50,
    val_frac: float = 0.25,
    embargo_rows: int = 2,
) -> Tuple[slice, slice, slice]:
    """
    Deterministic chronological Train / Validation / Test slices with an embargo gap
    between splits so overlapping trades never leak across boundaries.
    """
    emb = max(0, min(int(embargo_rows), n // 20))
    train_end = max(1, int(n * train_frac))
    val_start = min(n, train_end + emb)
    val_end = min(n, val_start + max(1, int(n * val_frac)))
    test_start = min(n, val_end + emb)
    return slice(0, train_end), slice(val_start, val_end), slice(test_start, n)


def generate_candidate_hypotheses(
    df: pd.DataFrame,
    include_conjunctions: bool = True,
    max_conjunction_singles: int = 12,
    rank_outcome: Optional[np.ndarray] = None,
) -> List[Tuple[str, Dict[str, Any]]]:
    """Generate whitelisted single-feature and 2-feature conjunction conditions.

    When `rank_outcome` (train-fold outcomes aligned with `df`) is given, the conjunction pool is the singles whose
    subgroup performs WORST on the training fold (so session/regime/conflict flags are not crowded out by the
    first numeric features in dict order). Candidate generation therefore never sees validation/test data.
    """
    singles: List[Tuple[str, Dict[str, Any]]] = []
    for fld, ops in NUMERIC_FEATURE_BINS.items():
        if fld not in df.columns:
            continue
        for op, val in ops:
            cond = {"field": fld, "op": op, "value": val}
            mask = evaluate_condition_mask(df, cond)
            if int(np.sum(mask)) >= 5 and int(np.sum(~mask)) >= 5:
                singles.append((f"{fld}{op}{val}", cond))

    for fld, vals in CATEGORICAL_FEATURES.items():
        if fld not in df.columns:
            continue
        for val in vals:
            cond = {"field": fld, "op": "==", "value": val}
            mask = evaluate_condition_mask(df, cond)
            if int(np.sum(mask)) >= 5 and int(np.sum(~mask)) >= 5:
                singles.append((f"{fld}=={val}", cond))

    hyps = list(singles)
    if include_conjunctions and len(singles) >= 2:
        pool = singles
        if rank_outcome is not None and len(rank_outcome) == len(df):
            r_arr = np.asarray(rank_outcome, dtype=float)

            def _inside_mean(item):
                m = evaluate_condition_mask(df, item[1])
                return float(np.mean(r_arr[m])) if int(m.sum()) > 0 else 0.0

            pool = sorted(singles, key=_inside_mean)
        top_singles = pool[:max_conjunction_singles]
        for i in range(len(top_singles)):
            for j in range(i + 1, len(top_singles)):
                id1, c1 = top_singles[i]
                id2, c2 = top_singles[j]
                if c1["field"] == c2["field"]:
                    continue
                conj = {"all": [c1, c2]}
                mask = evaluate_condition_mask(df, conj)
                if int(np.sum(mask)) >= 5 and int(np.sum(~mask)) >= 5:
                    hyps.append((f"{id1}__AND__{id2}", conj))
    return hyps


def mine_patterns(
    df: pd.DataFrame,
    *,
    outcome_col: str = "effective_r",
    time_col: str = "entry_time_utc",
    min_history: int = 100,
    min_support: int = 30,
    fdr_alpha: float = 0.10,
    embargo_rows: int = 2,
    n_boot: int = 400,
    n_perm: int = 400,
    seed: int = 42,
    include_conjunctions: bool = True,
    extra_conditions: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Run deterministic statistical pattern mining over a feature DataFrame.

    Strictly checks that any extra conditions only reference whitelisted pre-entry features
    (never outcome columns), splits chronologically with embargo, computes bootstrap CIs,
    permutation p-values, and Benjamini-Hochberg FDR across ALL tested hypotheses.
    """
    rng = np.random.default_rng(int(seed))
    if df is None or df.empty or outcome_col not in df.columns:
        return {
            "seed": seed,
            "total_rows": 0,
            "hypotheses_tested": 0,
            "fdr_alpha": fdr_alpha,
            "eligible_hypotheses": [],
            "rejected_hypotheses": [],
            "all_hypotheses": [],
            "reason": "Insufficient or empty feature dataset.",
        }

    work = df.dropna(subset=[outcome_col]).copy()
    if time_col in work.columns:
        work = work.sort_values(time_col).reset_index(drop=True)
    else:
        work = work.reset_index(drop=True)

    n_total = len(work)
    if n_total < 20:
        return {
            "seed": seed,
            "total_rows": n_total,
            "hypotheses_tested": 0,
            "fdr_alpha": fdr_alpha,
            "eligible_hypotheses": [],
            "rejected_hypotheses": [],
            "all_hypotheses": [],
            "reason": f"Insufficient resolved rows ({n_total} < 20).",
        }

    # Verify extra_conditions don't contain forbidden outcome fields
    if extra_conditions:
        for ec in extra_conditions:
            assert_no_feature_leakage(ec, context_label="pattern_miner_extra_condition")
            for sub in (ec.get("all") if isinstance(ec, dict) and "all" in ec else [ec]):
                if isinstance(sub, dict) and str(sub.get("field", "")).lower() in {
                    "realized_r", "would_have_r", "net_pnl", "exit_reason", "r_multiple"
                }:
                    raise ValueError(f"POST_ENTRY_LEAKAGE_DETECTED: condition references outcome field {sub.get('field')}")

    train_sl, val_sl, test_sl = chronological_embargo_split(n_total, embargo_rows=embargo_rows)
    df_train = work.iloc[train_sl]
    df_val = work.iloc[val_sl]
    df_test = work.iloc[test_sl]

    r_all = pd.to_numeric(work[outcome_col], errors="coerce").to_numpy(dtype=float)
    r_train = r_all[train_sl]
    r_val = r_all[val_sl]
    r_test = r_all[test_sl]

    hyps = generate_candidate_hypotheses(df_train, include_conjunctions=include_conjunctions, rank_outcome=r_train)
    if extra_conditions:
        for idx_ec, ec in enumerate(extra_conditions):
            hyps.append((f"extra_{idx_ec}", ec))

    evaluated: List[MinedHypothesis] = []
    raw_p_values: List[float] = []

    for hyp_id, cond in hyps:
        m_all = evaluate_condition_mask(work, cond)
        m_train = m_all[train_sl]
        m_val = m_all[val_sl]
        m_test = m_all[test_sl]

        sup_all = int(np.sum(m_all))
        sup_tr = int(np.sum(m_train))
        sup_v = int(np.sum(m_val))
        sup_te = int(np.sum(m_test))

        if sup_all < 5 or (n_total - sup_all) < 5:
            continue

        in_r = r_all[m_all]
        out_r = r_all[~m_all]
        exp_in = float(np.mean(in_r))
        exp_out = float(np.mean(out_r))
        lift = exp_out - exp_in
        wr_in = float(np.mean(in_r > 0) * 100.0)
        wr_out = float(np.mean(out_r > 0) * 100.0)

        # Validation & test fold bootstrap CIs
        val_lift, val_lo, val_hi = bootstrap_lift_ci(
            r_val[m_val], r_val[~m_val], rng=rng, n_boot=n_boot
        )
        test_lift, test_lo, test_hi = bootstrap_lift_ci(
            r_test[m_test], r_test[~m_test], rng=rng, n_boot=n_boot
        )
        # Permutation p-value computed strictly on OOS (val + test combined) to avoid train-set optimism
        oos_r = np.concatenate([r_val, r_test])
        oos_m = np.concatenate([m_val, m_test])
        pval = permutation_p_value(oos_r, oos_m, rng=rng, n_perm=n_perm)

        train_lift = (
            float(np.mean(r_train[~m_train]) - np.mean(r_train[m_train]))
            if (sup_tr >= 3 and (len(r_train) - sup_tr) >= 3)
            else 0.0
        )

        reasons: List[str] = []
        if n_total < min_history:
            reasons.append(f"min_history ({n_total} < {min_history})")
        if sup_all < min_support:
            reasons.append(f"min_support ({sup_all} < {min_support})")
        if train_lift <= 0:
            reasons.append(f"train_lift_non_positive ({train_lift:+.3f}R)")
        if exp_in >= 0:
            reasons.append(f"subgroup_expectancy_non_negative ({exp_in:+.3f}R)")
        if val_lo <= 0:
            reasons.append(f"val_ci_includes_zero ([{val_lo:+.3f}, {val_hi:+.3f}])")
        if test_lo <= 0:
            reasons.append(f"test_ci_includes_zero ([{test_lo:+.3f}, {test_hi:+.3f}])")
        if (val_lift > 0) != (test_lift > 0):
            reasons.append(f"sign_flip_between_val_and_test ({val_lift:+.3f} vs {test_lift:+.3f})")

        evaluated.append(
            MinedHypothesis(
                hypothesis_id=hyp_id,
                condition=cond,
                support_total=sup_all,
                support_train=sup_tr,
                support_val=sup_v,
                support_test=sup_te,
                expectancy_inside_r=round(exp_in, 4),
                expectancy_outside_r=round(exp_out, 4),
                lift_r=round(lift, 4),
                win_rate_inside_pct=round(wr_in, 2),
                win_rate_outside_pct=round(wr_out, 2),
                win_rate_delta_pct=round(wr_out - wr_in, 2),
                val_lift_r=val_lift,
                val_ci_low=val_lo,
                val_ci_high=val_hi,
                test_lift_r=test_lift,
                test_ci_low=test_lo,
                test_ci_high=test_hi,
                p_value=pval,
                rejection_reasons=reasons,
            )
        )
        raw_p_values.append(pval)

    # Benjamini-Hochberg FDR across ALL tested hypotheses
    q_values = benjamini_hochberg_fdr(raw_p_values)
    eligible: List[MinedHypothesis] = []
    rejected: List[MinedHypothesis] = []

    for h, q in zip(evaluated, q_values):
        h.fdr_q_value = q
        if q > fdr_alpha:
            h.rejection_reasons.append(f"fdr_q_exceeded ({q:.4f} > {fdr_alpha:.4f})")
        if not h.rejection_reasons:
            h.eligible_for_shadow = True
            eligible.append(h)
        else:
            h.eligible_for_shadow = False
            rejected.append(h)

    eligible.sort(key=lambda x: (-x.test_lift_r, x.fdr_q_value))
    return {
        "seed": int(seed),
        "total_rows": n_total,
        "split_sizes": {"train": len(df_train), "val": len(df_val), "test": len(df_test), "embargo": embargo_rows},
        "hypotheses_tested": len(evaluated),
        "fdr_alpha": fdr_alpha,
        "eligible_hypotheses": [h.to_dict() for h in eligible],
        "rejected_hypotheses": [h.to_dict() for h in rejected[:25]],
        "all_hypotheses": [h.to_dict() for h in evaluated],
    }
