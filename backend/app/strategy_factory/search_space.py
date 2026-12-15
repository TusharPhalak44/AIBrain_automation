"""Search-Space Generator, Canonical Combo Hashing, Neighbors, and Optuna TPE Sampler (V5 Phase 4).

Plan Section 5.1:
  - Canonical `CombinationSpec` with stable `combo_hash = sha256(canonical_json(combination))`.
  - Coarse grid generator first, then Bayesian refinement (Optuna TPE) around promising regions.
  - Parameter-neighbor generator (±1 grid step per numeric strategy param) for Section 5.3.7
    stability verification.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import itertools
import json
from typing import Any, Callable, Dict, List, Optional, Tuple


@dataclass
class CombinationSpec:
    """Canonical specification of one Strategy Factory candidate combination."""

    strategy_id: str
    strategy_params: Dict[str, Any]
    symbol: str
    signal_tf: str = "M15"
    trigger_tf: str = "M15"
    htf_filter: str = "NONE"  # NONE | H1 | H4 | CONSENSUS
    session_window: str = "ALL"  # ALL | ASIA | LONDON | NY | LONDON_NY_OVERLAP | HH:MM-HH:MM
    days_of_week: List[int] = field(default_factory=lambda: [0, 1, 2, 3, 4])
    news_filter: Dict[str, Any] = field(default_factory=lambda: {"enabled": True, "minutes": 15})
    entry_rule: Dict[str, Any] = field(default_factory=lambda: {"entry_type": "MARKET", "trigger_tf": "M15", "max_entry_drift_atr": 0.15, "limit_ttl_bars": 12})
    sl_rule: Dict[str, Any] = field(default_factory=lambda: {"sl_mode": "ATR_MULT", "atr_tf": "M15", "atr_mult": 1.5, "sl_buffer_atr": 0.20})
    tp_rule: Dict[str, Any] = field(default_factory=lambda: {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 70})
    exit_profile: Dict[str, Any] = field(default_factory=lambda: {"trail_mode": "HWM_TIERS", "be_trigger_r": 0.60, "be_offset_r": 0.05, "partial_pct_at_tp1": 70, "time_stop_bars": 0, "weekend_triple_swap_exit": True})
    regime_filter: Dict[str, Any] = field(default_factory=lambda: {"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0})

    def to_canonical_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["symbol"] = str(d["symbol"]).upper()
        d["signal_tf"] = str(d["signal_tf"]).upper()
        d["trigger_tf"] = str(d["trigger_tf"]).upper()
        d["htf_filter"] = str(d["htf_filter"]).upper()
        d["session_window"] = str(d["session_window"]).upper()
        d["days_of_week"] = sorted(int(x) for x in d["days_of_week"])
        return d

    def canonical_json(self) -> str:
        return json.dumps(self.to_canonical_dict(), sort_keys=True, separators=(",", ":"))

    @property
    def combo_hash(self) -> str:
        return compute_combo_hash(self.to_canonical_dict())


def compute_combo_hash(combination_dict: Dict[str, Any]) -> str:
    """Deterministic SHA-256 hash of canonical JSON representation of a combination."""
    canonical = json.dumps(combination_dict, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _coarse_values_for_param(spec: Dict[str, Any], max_points: int = 3) -> List[Any]:
    p_type = spec.get("type", "float")
    default = spec.get("default")
    if p_type == "bool":
        return [bool(default)]
    if p_type == "choice":
        choices = list(spec.get("choices") or [default])
        return choices[:max_points]
    lo = spec.get("min", default)
    hi = spec.get("max", default)
    step = spec.get("step")
    if lo is None or hi is None or lo == hi:
        return [default]

    if p_type == "int":
        lo_i, hi_i, def_i = int(lo), int(hi), int(default)
        step_i = max(1, int(step or 1))
        mid_i = def_i
        low_pt = max(lo_i, mid_i - step_i)
        high_pt = min(hi_i, mid_i + step_i)
        pts = sorted({low_pt, mid_i, high_pt})
        return pts[:max_points]

    # float
    lo_f, hi_f, def_f = float(lo), float(hi), float(default)
    step_f = float(step or ((hi_f - lo_f) / 4.0 or 0.1))
    low_pt = round(max(lo_f, def_f - step_f), 4)
    high_pt = round(min(hi_f, def_f + step_f), 4)
    pts = sorted({low_pt, round(def_f, 4), high_pt})
    return pts[:max_points]


def generate_coarse_grid(
    *,
    strategy_id: str,
    params_schema: Dict[str, Dict[str, Any]],
    symbol: str,
    signal_tf: str = "M15",
    trigger_tf: str = "M15",
    htf_filters: Optional[List[str]] = None,
    session_windows: Optional[List[str]] = None,
    sl_rules: Optional[List[Dict[str, Any]]] = None,
    tp_rules: Optional[List[Dict[str, Any]]] = None,
    exit_profiles: Optional[List[Dict[str, Any]]] = None,
    regime_filters: Optional[List[Dict[str, Any]]] = None,
    param_overrides_grid: Optional[Dict[str, List[Any]]] = None,
    max_candidates: int = 36,
) -> List[CombinationSpec]:
    """Generate a bounded, deterministic coarse grid of `CombinationSpec` candidates."""
    htf_list = htf_filters or ["NONE", "H1"]
    sess_list = session_windows or ["ALL"]
    sl_list = sl_rules or [
        {"sl_mode": "ATR_MULT", "atr_tf": signal_tf.upper(), "atr_mult": 1.5, "sl_buffer_atr": 0.20},
    ]
    tp_list = tp_rules or [
        {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 70},
    ]
    exit_list = exit_profiles or [
        {"trail_mode": "HWM_TIERS", "be_trigger_r": 0.60, "be_offset_r": 0.05, "partial_pct_at_tp1": 70, "time_stop_bars": 0, "weekend_triple_swap_exit": True},
        {"trail_mode": "ATR_CHANDELIER", "be_trigger_r": 0.60, "be_offset_r": 0.05, "partial_pct_at_tp1": 50, "chandelier_atr_mult": 2.0, "time_stop_bars": 0, "weekend_triple_swap_exit": True},
    ]
    reg_list = regime_filters or [{"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0}]

    # Build strategy-param grid
    param_keys = sorted(params_schema.keys())
    param_value_lists: List[List[Any]] = []
    for k in param_keys:
        if param_overrides_grid and k in param_overrides_grid:
            param_value_lists.append(list(param_overrides_grid[k]))
        else:
            # Keep non-override params compact (at most 2 points on coarse pass) so grid stays bounded
            spec = params_schema[k]
            pts = _coarse_values_for_param(spec, max_points=2)
            param_value_lists.append(pts)

    param_combos: List[Dict[str, Any]] = []
    if param_keys:
        for vals in itertools.product(*param_value_lists):
            param_combos.append(dict(zip(param_keys, vals)))
    else:
        param_combos.append({})

    seen_hashes: set[str] = set()
    combos: List[CombinationSpec] = []

    for p_dict, htf, sess, sl_r, tp_r, ex_p, reg in itertools.product(
        param_combos, htf_list, sess_list, sl_list, tp_list, exit_list, reg_list
    ):
        # Keep partial_pct consistent between tp_rule and exit_profile
        ex_synced = dict(ex_p)
        tp_synced = dict(tp_r)
        if "partial_pct_at_tp1" in ex_synced:
            tp_synced["partial_pct_at_tp1"] = int(ex_synced["partial_pct_at_tp1"])
        spec_obj = CombinationSpec(
            strategy_id=strategy_id,
            strategy_params=dict(p_dict),
            symbol=symbol.upper(),
            signal_tf=signal_tf.upper(),
            trigger_tf=trigger_tf.upper(),
            htf_filter=htf.upper(),
            session_window=sess.upper(),
            entry_rule={"entry_type": str(p_dict.get("entry_type", "MARKET")).upper(), "trigger_tf": trigger_tf.upper(), "max_entry_drift_atr": 0.15, "limit_ttl_bars": 12},
            sl_rule=sl_r,
            tp_rule=tp_synced,
            exit_profile=ex_synced,
            regime_filter=reg,
        )
        ch = spec_obj.combo_hash
        if ch not in seen_hashes:
            seen_hashes.add(ch)
            combos.append(spec_obj)
            if len(combos) >= int(max_candidates):
                break
    return combos


def generate_param_neighbors(
    base_combo: CombinationSpec,
    params_schema: Dict[str, Dict[str, Any]],
    max_neighbors: int = 8,
) -> List[CombinationSpec]:
    """Generate ±1 grid-step neighbors on each numeric strategy parameter (Plan Section 5.3.7)."""
    neighbors: List[CombinationSpec] = []
    seen: set[str] = {base_combo.combo_hash}

    for k, spec in sorted(params_schema.items()):
        p_type = spec.get("type")
        if p_type not in ("int", "float"):
            continue
        if k not in base_combo.strategy_params:
            continue
        cur = base_combo.strategy_params[k]
        lo = spec.get("min", cur)
        hi = spec.get("max", cur)
        step = spec.get("step")
        if step is None or float(step) <= 0:
            continue

        for delta in (-1, +1):
            if p_type == "int":
                cand = int(cur) + delta * int(step)
                cand = max(int(lo), min(int(hi), cand))
                if cand == int(cur):
                    continue
            else:
                cand = round(float(cur) + delta * float(step), 4)
                cand = round(max(float(lo), min(float(hi), cand)), 4)
                if abs(cand - float(cur)) < 1e-9:
                    continue

            new_params = dict(base_combo.strategy_params)
            new_params[k] = cand
            nb = CombinationSpec(
                strategy_id=base_combo.strategy_id,
                strategy_params=new_params,
                symbol=base_combo.symbol,
                signal_tf=base_combo.signal_tf,
                trigger_tf=base_combo.trigger_tf,
                htf_filter=base_combo.htf_filter,
                session_window=base_combo.session_window,
                days_of_week=list(base_combo.days_of_week),
                news_filter=dict(base_combo.news_filter),
                entry_rule=dict(base_combo.entry_rule),
                sl_rule=dict(base_combo.sl_rule),
                tp_rule=dict(base_combo.tp_rule),
                exit_profile=dict(base_combo.exit_profile),
                regime_filter=dict(base_combo.regime_filter),
            )
            if nb.combo_hash not in seen:
                seen.add(nb.combo_hash)
                neighbors.append(nb)
                if len(neighbors) >= int(max_neighbors):
                    return neighbors
    return neighbors


def run_optuna_tpe_refinement(
    *,
    base_combo: CombinationSpec,
    params_schema: Dict[str, Dict[str, Any]],
    evaluate_fn: Callable[[CombinationSpec], Tuple[float, Dict[str, Any]]],
    n_trials: int = 8,
    seed: int = 42,
    already_seen_hashes: Optional[set[str]] = None,
) -> List[Tuple[CombinationSpec, float, Dict[str, Any]]]:
    """Run Bayesian refinement (Optuna TPE) strictly around a promising coarse-grid region.

    Every trial (including losers) is returned so the factory logs and counts ALL trials
    for Deflated Sharpe and BH FDR (Requirement #2).
    """
    if n_trials <= 0:
        return []

    import optuna

    optuna.logging.set_verbosity(optuna.logging.WARNING)
    sampler = optuna.samplers.TPESampler(seed=int(seed))
    study = optuna.create_study(direction="maximize", sampler=sampler)

    seen = set(already_seen_hashes or set())
    results: List[Tuple[CombinationSpec, float, Dict[str, Any]]] = []

    def _objective(trial: optuna.Trial) -> float:
        cand_params = dict(base_combo.strategy_params)
        for k, spec in sorted(params_schema.items()):
            p_type = spec.get("type")
            cur = cand_params.get(k, spec.get("default"))
            if p_type == "int":
                lo = int(spec.get("min", cur))
                hi = int(spec.get("max", cur))
                step = max(1, int(spec.get("step", 1)))
                # Local window around promising region (±2 steps, clamped to schema bounds)
                w_lo = max(lo, int(cur) - 2 * step)
                w_hi = min(hi, int(cur) + 2 * step)
                if w_hi > w_lo:
                    cand_params[k] = int(trial.suggest_int(k, w_lo, w_hi, step=step))
            elif p_type == "float":
                lo = float(spec.get("min", cur))
                hi = float(spec.get("max", cur))
                step = float(spec.get("step", 0.1))
                w_lo = round(max(lo, float(cur) - 2.0 * step), 4)
                w_hi = round(min(hi, float(cur) + 2.0 * step), 4)
                if w_hi > w_lo:
                    cand_params[k] = round(float(trial.suggest_float(k, w_lo, w_hi, step=step)), 4)
            elif p_type == "choice":
                choices = list(spec.get("choices") or [cur])
                if len(choices) > 1:
                    cand_params[k] = trial.suggest_categorical(k, choices)

        cand = CombinationSpec(
            strategy_id=base_combo.strategy_id,
            strategy_params=cand_params,
            symbol=base_combo.symbol,
            signal_tf=base_combo.signal_tf,
            trigger_tf=base_combo.trigger_tf,
            htf_filter=base_combo.htf_filter,
            session_window=base_combo.session_window,
            days_of_week=list(base_combo.days_of_week),
            news_filter=dict(base_combo.news_filter),
            entry_rule=dict(base_combo.entry_rule),
            sl_rule=dict(base_combo.sl_rule),
            tp_rule=dict(base_combo.tp_rule),
            exit_profile=dict(base_combo.exit_profile),
            regime_filter=dict(base_combo.regime_filter),
        )
        obj_score, eval_payload = evaluate_fn(cand)
        if cand.combo_hash not in seen:
            seen.add(cand.combo_hash)
        results.append((cand, float(obj_score), eval_payload))
        return float(obj_score)

    study.optimize(_objective, n_trials=int(n_trials), show_progress_bar=False)
    return results
