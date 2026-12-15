"""Anchored Walk-Forward Parameter Optimizer (AIBrain V4 Phase 3.7).

Optimizes ONLY a strictly whitelisted parameter set:
  `sl_atr_mult`, `tp_atr_cap`, `m1_body_min_pct`, `m1_wick_min_pct`,
  `min_rr_scalp`, `min_rr_swing`, `plan_ttl_min`.

Safety & Honesty Controls:
1. Never optimizes on the same data it is evaluated on (anchored expanding-window
   walk-forward splits strictly ordered in time).
2. Parameter-stability check: immediate grid neighbors of the selected optimum must
   also retain positive/acceptable expectancy (rejects fragile isolated spikes).
3. Out-of-sample improvement requirement over baseline before creating a `ParamSet`.
4. New `ParamSet` rows are ALWAYS persisted with `status = "SHADOW"` (never auto-applied
   to live execution until explicitly approved via API).
"""

from __future__ import annotations

from decimal import Decimal
import itertools
import json
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple
import numpy as np
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.db.models import ParamSet

logger = logging.getLogger(__name__)

WHITELISTED_PARAM_BOUNDS: Dict[str, Tuple[float, float]] = {
    "sl_atr_mult": (0.8, 3.0),
    "tp_atr_cap": (2.5, 10.0),
    "m1_body_min_pct": (0.35, 0.85),
    "m1_wick_min_pct": (0.20, 0.70),
    "min_rr_scalp": (1.2, 3.0),
    "min_rr_swing": (1.5, 4.0),
    "plan_ttl_min": (15.0, 240.0),
}


def validate_param_grid(param_grid: Dict[str, List[float]]) -> Tuple[bool, str]:
    if not isinstance(param_grid, dict) or not param_grid:
        return False, "param_grid must be a non-empty dictionary."
    for k, vals in param_grid.items():
        if k not in WHITELISTED_PARAM_BOUNDS:
            return False, f"Parameter '{k}' is NOT in the allowed optimization whitelist."
        lo, hi = WHITELISTED_PARAM_BOUNDS[k]
        if not isinstance(vals, list) or not vals:
            return False, f"Parameter '{k}' must have a non-empty list of candidate values."
        for v in vals:
            fv = float(v)
            if fv < lo or fv > hi:
                return False, f"Parameter '{k}' value {fv} outside safe bounds [{lo}, {hi}]."
    return True, "OK"


def run_anchored_walk_forward_optimization(
    *,
    symbol: str,
    mode: str,
    records: List[Dict[str, Any]],
    param_grid: Dict[str, List[float]],
    baseline_params: Dict[str, float],
    evaluator: Callable[[List[Dict[str, Any]], Dict[str, float]], Dict[str, Any]],
    n_folds: int = 3,
    min_oos_trades: int = 15,
    min_stability_ratio: float = 0.50,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """
    Execute anchored walk-forward optimization over strictly chronological `records`.

    Each fold k expands the training window [0 : split_k] and evaluates OOS on
    [split_k : split_{k+1}] — NEVER optimizing on evaluation data.
    """
    ok, err = validate_param_grid(param_grid)
    if not ok:
        return {"approved_for_shadow": False, "reason": err}

    n = len(records)
    if n < max(30, n_folds * 10):
        return {"approved_for_shadow": False, "reason": f"Insufficient records ({n}) for {n_folds}-fold anchored walk-forward."}

    keys = sorted(param_grid.keys())
    grid_lists = [sorted(float(v) for v in param_grid[k]) for k in keys]
    combos = [dict(zip(keys, prod)) for prod in itertools.product(*grid_lists)]
    if len(combos) > 128:
        combos = combos[:128]

    # Build anchored fold boundaries (e.g. for 3 folds: train 40%, 60%, 80% -> test next 20% each)
    fold_step = int(n * 0.60 / n_folds)
    first_train_end = n - fold_step * n_folds
    fold_results: List[Dict[str, Any]] = []
    oos_scores_by_combo: Dict[int, List[float]] = {idx: [] for idx in range(len(combos))}
    train_scores_by_combo: Dict[int, List[float]] = {idx: [] for idx in range(len(combos))}
    baseline_oos_scores: List[float] = []
    total_oos_trades = 0

    for f_idx in range(n_folds):
        tr_end = first_train_end + f_idx * fold_step
        te_end = n if f_idx == n_folds - 1 else tr_end + fold_step
        train_slice = records[:tr_end]
        test_slice = records[tr_end:te_end]

        # Evaluate baseline on OOS slice
        base_oos = evaluator(test_slice, baseline_params)
        baseline_oos_scores.append(float(base_oos.get("expectancy_r", 0.0)))

        # Evaluate all candidate combos on TRAIN slice only to pick fold winner
        best_idx = 0
        best_tr_exp = -1e9
        for c_idx, combo in enumerate(combos):
            tr_res = evaluator(train_slice, combo)
            tr_exp = float(tr_res.get("expectancy_r", 0.0))
            train_scores_by_combo[c_idx].append(tr_exp)
            if tr_exp > best_tr_exp:
                best_tr_exp = tr_exp
                best_idx = c_idx
            # Also track combo OOS for neighbor stability calculation
            te_res = evaluator(test_slice, combo)
            oos_scores_by_combo[c_idx].append(float(te_res.get("expectancy_r", 0.0)))

        chosen_te = evaluator(test_slice, combos[best_idx])
        total_oos_trades += int(chosen_te.get("trades", 0))
        fold_results.append({
            "fold": f_idx + 1,
            "train_rows": len(train_slice),
            "test_rows": len(test_slice),
            "selected_params": combos[best_idx],
            "train_expectancy_r": round(best_tr_exp, 4),
            "oos_expectancy_r": round(float(chosen_te.get("expectancy_r", 0.0)), 4),
            "baseline_oos_expectancy_r": round(float(base_oos.get("expectancy_r", 0.0)), 4),
        })

    # Choose parameter set with highest mean train expectancy, then validate OOS & neighbor stability
    mean_train = [float(np.mean(train_scores_by_combo[i])) for i in range(len(combos))]
    mean_oos = [float(np.mean(oos_scores_by_combo[i])) for i in range(len(combos))]
    winner_idx = int(np.argmax(mean_train))
    winner_params = combos[winner_idx]
    winner_train_exp = round(mean_train[winner_idx], 4)
    winner_oos_exp = round(mean_oos[winner_idx], 4)
    baseline_oos_exp = round(float(np.mean(baseline_oos_scores)), 4)

    # Parameter-stability neighbor check: immediate +/- 1 grid index neighbors on each axis
    neighbor_oos: List[float] = []
    winner_coords = [grid_lists[d].index(winner_params[keys[d]]) for d in range(len(keys))]
    for c_idx, combo in enumerate(combos):
        if c_idx == winner_idx:
            continue
        coords = [grid_lists[d].index(combo[keys[d]]) for d in range(len(keys))]
        l1_dist = sum(abs(a - b) for a, b in zip(winner_coords, coords))
        if l1_dist == 1:
            neighbor_oos.append(mean_oos[c_idx])

    if neighbor_oos:
        decent_neighbors = sum(
            1 for v in neighbor_oos if v > 0 and v >= (winner_oos_exp * 0.5)
        )
        stability_score = round(decent_neighbors / len(neighbor_oos), 4)
    else:
        stability_score = 1.0 if winner_oos_exp > 0 else 0.0

    reasons: List[str] = []
    if total_oos_trades < min_oos_trades:
        reasons.append(f"OOS trade count {total_oos_trades} < minimum {min_oos_trades}.")
    if winner_oos_exp <= baseline_oos_exp:
        reasons.append(f"OOS expectancy ({winner_oos_exp:+.4f}R) did not improve over baseline ({baseline_oos_exp:+.4f}R).")
    if winner_oos_exp <= 0.0:
        reasons.append(f"OOS expectancy ({winner_oos_exp:+.4f}R) is non-positive.")
    if stability_score < min_stability_ratio:
        reasons.append(f"Neighbor stability score ({stability_score:.2f}) < threshold ({min_stability_ratio:.2f}); optimum looks isolated/overfit.")

    approved_for_shadow = len(reasons) == 0
    saved_id: Optional[int] = None

    if db is not None and approved_for_shadow:
        prev_ver = (
            db.query(ParamSet)
            .filter_by(symbol=symbol, mode=mode.upper())
            .order_by(ParamSet.version.desc())
            .first()
        )
        next_ver = (prev_ver.version + 1) if prev_ver else 1
        ps = ParamSet(
            symbol=symbol,
            mode=mode.upper(),
            version=next_ver,
            status="SHADOW",
            params_json=json.dumps(winner_params),
            train_expectancy_r=Decimal(str(winner_train_exp)),
            oos_expectancy_r=Decimal(str(winner_oos_exp)),
            stability_score=Decimal(str(stability_score)),
            sample_trades=total_oos_trades,
            walk_forward_summary_json=json.dumps({
                "folds": fold_results,
                "baseline_oos_expectancy_r": baseline_oos_exp,
                "neighbor_oos_scores": [round(x, 4) for x in neighbor_oos],
            }),
            created_at_utc=now_utc(),
        )
        db.add(ps)
        db.commit()
        db.refresh(ps)
        saved_id = ps.id

    return {
        "approved_for_shadow": approved_for_shadow,
        "param_set_id": saved_id,
        "status": "SHADOW" if approved_for_shadow else "REJECTED",
        "selected_params": winner_params,
        "train_expectancy_r": winner_train_exp,
        "oos_expectancy_r": winner_oos_exp,
        "baseline_oos_expectancy_r": baseline_oos_exp,
        "stability_score": stability_score,
        "oos_trades": total_oos_trades,
        "folds": fold_results,
        "rejection_reasons": reasons,
    }
