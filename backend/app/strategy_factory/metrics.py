"""Statistical Validation Metrics, Deflated Sharpe, BH FDR, Monte Carlo & Scoring (V5 Phase 4).

Plan Sections 5.3 & 5.4:
  - Win rate, avg win/loss R, expectancy R + bootstrap 95% CI.
  - Profit factor, Sharpe, Sortino, max DD (R & %), max consecutive losses, time under water,
    average holding time, cost share (total_costs / gross_profit).
  - Deflated Sharpe Ratio (Bailey & López de Prado 2014) using TOTAL trial count `n_trials`
    (grid + Optuna + reruns) via `scipy.stats.norm`.
  - One-sided bootstrap/t-test p-value + Benjamini-Hochberg FDR at q=0.10 (reusing
    `benjamini_hochberg_fdr` from `pattern_miner`).
  - 1,000x Monte Carlo trade-order resampling -> 95th percentile max DD in R.
  - Monthly profit concentration check (no single month > 30% of positive profit).
  - Composite score: `lower_95%_CI(OOS expectancy R) * sqrt(trades/yr) - lambda * MC_95%_maxDD`.
"""

from __future__ import annotations

from datetime import datetime
import math
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from scipy.stats import norm

from backend.app.ai_brain.learning.pattern_miner import benjamini_hochberg_fdr


_EULER_MASCHERONI = 0.5772156649015329

# Display & evidence caps (never display misleading 99.0 PF from zero-loss tiny samples)
MAX_DISPLAY_PROFIT_FACTOR = 10.0
MIN_EVIDENCE_TRADES = 100


def cap_profit_factor(value: Any, *, max_pf: float = MAX_DISPLAY_PROFIT_FACTOR) -> float:
    """Cap displayed/stored Profit Factor to a realistic finite ceiling (never 99/99.99)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(v) or v < 0.0:
        return 0.0
    return round(min(float(max_pf), v), 4)


def bootstrap_expectancy_ci(
    r_values: np.ndarray,
    *,
    n_boot: int = 1000,
    alpha: float = 0.05,
    seed: int = 42,
) -> Tuple[float, float, float]:
    """Return `(mean_r, ci_low, ci_high)` via deterministic vectorized bootstrap."""
    n = len(r_values)
    if n == 0:
        return 0.0, -1.0, 1.0
    obs = float(np.mean(r_values))
    if n < 3:
        return round(obs, 4), round(obs - 1.0, 4), round(obs + 1.0, 4)
    rng = np.random.default_rng(int(seed))
    idx = rng.integers(0, n, size=(int(n_boot), n))
    means = np.mean(r_values[idx], axis=1)
    lo = float(np.quantile(means, alpha / 2.0))
    hi = float(np.quantile(means, 1.0 - alpha / 2.0))
    return round(obs, 4), round(lo, 4), round(hi, 4)


def one_sided_expectancy_p_value(r_values: np.ndarray) -> float:
    """One-sided normal-approx / Student-t p-value testing H1: E[R] > 0."""
    n = len(r_values)
    if n < 5:
        return 1.0
    mean_r = float(np.mean(r_values))
    std_r = float(np.std(r_values, ddof=1))
    if std_r <= 1e-12:
        return 0.0 if mean_r > 0 else 1.0
    t_stat = mean_r / (std_r / math.sqrt(n))
    p = float(1.0 - norm.cdf(t_stat))
    return round(max(0.0, min(1.0, p)), 6)


def compute_deflated_sharpe_ratio(
    r_values: np.ndarray,
    *,
    n_trials: int,
    trials_sharpe_std: float = 0.25,
) -> float:
    """Bailey & López de Prado (2014) Deflated Sharpe Ratio probability in [0, 1].

    Uses TOTAL trials tested (`n_trials` = grid + Optuna + reruns) to raise the
    expected maximum Sharpe benchmark `SR*` under the null hypothesis of zero skill.
    """
    n = len(r_values)
    if n < 5:
        return 0.0
    mean_r = float(np.mean(r_values))
    std_r = float(np.std(r_values, ddof=1))
    if std_r <= 1e-12:
        return 0.0 if mean_r <= 0 else 1.0

    # Per-trade Sharpe ratio (scale-free across trade frequencies)
    sr = mean_r / std_r
    centered = (r_values - mean_r) / std_r
    skew = float(np.mean(centered ** 3))
    kurt = float(np.mean(centered ** 4))

    # Expected maximum SR under null across N_trials independent tests
    m = max(1, int(n_trials))
    if m == 1:
        sr_star = 0.0
    else:
        z1 = float(norm.ppf(1.0 - 1.0 / m))
        z2 = float(norm.ppf(1.0 - 1.0 / (m * math.e)))
        sr_star = max(0.0, float(trials_sharpe_std) * ((1.0 - _EULER_MASCHERONI) * z1 + _EULER_MASCHERONI * z2))

    # Variance of SR estimator accounting for non-normality (skewness & kurtosis)
    denom_inner = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2)
    denom_inner = max(1e-6, denom_inner)
    z_dsr = ((sr - sr_star) * math.sqrt(max(1, n - 1))) / math.sqrt(denom_inner)
    dsr = float(norm.cdf(z_dsr))
    return round(max(0.0, min(1.0, dsr)), 4)


def monte_carlo_max_dd_r(
    r_values: np.ndarray,
    *,
    n_resamples: int = 1000,
    percentile: float = 95.0,
    seed: int = 42,
) -> float:
    """Resample trade order `n_resamples` times (default 1,000) and return the 95th-percentile max DD in R."""
    n = len(r_values)
    if n == 0:
        return 0.0
    rng = np.random.default_rng(int(seed))
    max_dds = np.empty(int(n_resamples), dtype=float)
    for k in range(int(n_resamples)):
        perm = rng.permutation(r_values)
        eq = np.cumsum(perm)
        peaks = np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:]
        dds = peaks - eq
        max_dds[k] = float(np.max(dds)) if len(dds) > 0 else 0.0
    return round(float(np.percentile(max_dds, percentile)), 4)


def compute_monthly_profit_concentration(trades: List[Dict[str, Any]]) -> Tuple[float, int, Dict[str, float]]:
    """Return `(max_single_month_share, distinct_months, month_r_totals)` for positive-profit months.

    Plan Section 5.3.7: No single calendar month may contribute > 30% of total profit.
    """
    month_totals: Dict[str, float] = {}
    for tr in trades:
        raw_t = tr.get("exit_time") or tr.get("entry_time")
        if not raw_t:
            continue
        try:
            s = str(raw_t)
            ym = s[:7]  # YYYY-MM
        except Exception:
            continue
        month_totals[ym] = month_totals.get(ym, 0.0) + float(tr.get("r_multiple", 0.0))

    distinct_months = len(month_totals)
    total_net_r = sum(month_totals.values())
    if total_net_r <= 0.0 or distinct_months == 0:
        return 1.0, distinct_months, {k: round(v, 4) for k, v in month_totals.items()}

    max_month_r = max(month_totals.values())
    share = max_month_r / total_net_r
    return round(float(share), 4), distinct_months, {k: round(v, 4) for k, v in month_totals.items()}


def compute_window_metrics(
    trades: List[Dict[str, Any]],
    *,
    period_start_utc: Optional[datetime] = None,
    period_end_utc: Optional[datetime] = None,
    n_trials: int = 1,
    initial_equity: float = 10000.0,
    mc_resamples: int = 1000,
    seed: int = 42,
    lambda_dd: float = 0.05,
) -> Dict[str, Any]:
    """Compute all Plan Sections 5.3 & 5.4 statistics for a trade list."""
    n = len(trades)
    if n == 0:
        return {
            "trades": 0,
            "win_rate": 0.0,
            "avg_win_r": 0.0,
            "avg_loss_r": 0.0,
            "expectancy_r": 0.0,
            "expectancy_ci_low": -1.0,
            "expectancy_ci_high": 1.0,
            "profit_factor": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "deflated_sharpe": 0.0,
            "p_value": 1.0,
            "fdr_q": 1.0,
            "max_dd_r": 0.0,
            "max_dd_pct": 0.0,
            "max_consecutive_losses": 0,
            "time_under_water_bars": 0,
            "avg_holding_minutes": 0.0,
            "cost_share": 1.0,
            "net_pnl_usd": 0.0,
            "mc_dd95_r": 0.0,
            "max_month_share": 1.0,
            "distinct_months": 0,
            "trades_per_year": 0.0,
            "score": -999.0,
        }

    r_arr = np.array([float(t.get("r_multiple", 0.0)) for t in trades], dtype=float)
    net_arr = np.array([float(t.get("net_pnl", 0.0)) for t in trades], dtype=float)
    gross_arr = np.array([float(t.get("gross_pnl", 0.0)) for t in trades], dtype=float)
    cost_arr = np.array(
        [
            abs(float(t.get("spread_cost", 0.0)))
            + abs(float(t.get("commission", 0.0)))
            + abs(float(t.get("swap_cost", 0.0)))
            + abs(float(t.get("slippage_cost", 0.0)))
            for t in trades
        ],
        dtype=float,
    )
    hold_arr = np.array([float(t.get("hold_minutes", 0.0)) for t in trades], dtype=float)

    wins = r_arr[r_arr > 0]
    losses = r_arr[r_arr <= 0]
    win_rate = float(len(wins) / n)
    avg_win_r = float(np.mean(wins)) if len(wins) > 0 else 0.0
    avg_loss_r = float(abs(np.mean(losses))) if len(losses) > 0 else 0.0

    exp_r, ci_lo, ci_hi = bootstrap_expectancy_ci(r_arr, n_boot=1000, alpha=0.05, seed=seed)
    p_val = one_sided_expectancy_p_value(r_arr)

    gross_win_r = float(np.sum(wins)) if len(wins) > 0 else 0.0
    gross_loss_r = float(abs(np.sum(losses))) if len(losses) > 0 else 0.0
    if gross_loss_r > 1e-9:
        pf = gross_win_r / gross_loss_r
    else:
        pf = 10.0 if gross_win_r > 0 else 0.0

    # Annualization factor based on span in years
    span_years = 1.0
    if period_start_utc is not None and period_end_utc is not None:
        span_days = max(1.0, (period_end_utc - period_start_utc).total_seconds() / 86400.0)
        span_years = max(span_days / 365.25, 1.0 / 52.0)
    trades_per_year = float(n / span_years)

    mean_r = float(np.mean(r_arr))
    std_r = float(np.std(r_arr, ddof=1)) if n > 1 else 0.0
    downside = r_arr[r_arr < 0]
    down_std = float(np.std(downside, ddof=1)) if len(downside) > 1 else (std_r if std_r > 0 else 0.0)

    ann_scale = math.sqrt(max(1.0, trades_per_year))
    sharpe = (mean_r / std_r) * ann_scale if std_r > 1e-12 else 0.0
    sortino = (mean_r / down_std) * ann_scale if down_std > 1e-12 else 0.0

    dsr = compute_deflated_sharpe_ratio(r_arr, n_trials=n_trials)

    # Drawdowns, consecutive losses, and time under water (in trades/bars)
    eq_r = np.cumsum(r_arr)
    peak_r = 0.0
    max_dd_r = 0.0
    tuw = 0
    max_tuw = 0
    for val in eq_r:
        if val >= peak_r:
            peak_r = float(val)
            tuw = 0
        else:
            dd = peak_r - float(val)
            if dd > max_dd_r:
                max_dd_r = dd
            tuw += 1
            if tuw > max_tuw:
                max_tuw = tuw

    # Equity % drawdown
    eq_usd = initial_equity + np.cumsum(net_arr)
    peak_usd = initial_equity
    max_dd_pct = 0.0
    for val in eq_usd:
        if val > peak_usd:
            peak_usd = float(val)
        elif peak_usd > 0:
            dd_pct = ((peak_usd - float(val)) / peak_usd) * 100.0
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

    # Max consecutive losses
    cur_consec = 0
    max_consec = 0
    for r in r_arr:
        if r <= 0:
            cur_consec += 1
            if cur_consec > max_consec:
                max_consec = cur_consec
        else:
            cur_consec = 0

    total_costs = float(np.sum(cost_arr))
    gross_pos = float(np.sum(gross_arr[gross_arr > 0]))
    cost_share = (total_costs / gross_pos) if gross_pos > 1e-9 else 1.0

    mc_dd95 = monte_carlo_max_dd_r(r_arr, n_resamples=mc_resamples, percentile=95.0, seed=seed)
    max_month_share, distinct_months, _ = compute_monthly_profit_concentration(trades)

    # Plan Section 5.4 Composite Score:
    # score = lower_95%_CI(OOS expectancy R) * sqrt(trades/yr) - lambda * MC_95%_maxDD
    score = (ci_lo * math.sqrt(max(1.0, trades_per_year))) - (float(lambda_dd) * mc_dd95)

    return {
        "trades": int(n),
        "win_rate": round(win_rate, 4),
        "avg_win_r": round(avg_win_r, 4),
        "avg_loss_r": round(avg_loss_r, 4),
        "expectancy_r": round(exp_r, 4),
        "expectancy_ci_low": round(ci_lo, 4),
        "expectancy_ci_high": round(ci_hi, 4),
        "profit_factor": cap_profit_factor(pf),
        "sharpe": round(max(-99.0, min(99.0, sharpe)), 4),
        "sortino": round(max(-99.0, min(99.0, sortino)), 4),
        "deflated_sharpe": round(dsr, 4),
        "p_value": p_val,
        "fdr_q": 1.0,  # populated across all trials via apply_fdr_across_trials()
        "max_dd_r": round(max_dd_r, 4),
        "max_dd_pct": round(min(100.0, max_dd_pct), 4),
        "max_consecutive_losses": int(max_consec),
        "time_under_water_bars": int(max_tuw),
        "avg_holding_minutes": round(float(np.mean(hold_arr)), 2),
        "cost_share": round(min(9.9999, cost_share), 4),
        "net_pnl_usd": round(float(np.sum(net_arr)), 2),
        "mc_dd95_r": round(mc_dd95, 4),
        "max_month_share": round(max_month_share, 4),
        "distinct_months": int(distinct_months),
        "trades_per_year": round(trades_per_year, 2),
        "score": round(score, 4),
    }


def apply_fdr_across_trials(
    p_values: List[float],
    total_trials_tested: Optional[int] = None,
) -> List[float]:
    """Compute Benjamini-Hochberg FDR q-values accounting for TOTAL trials tested.

    If `total_trials_tested > len(p_values)` (e.g., earlier rejected trials or prior runs
    in the same family), pads with neutral p=1.0 entries so BH correction penalizes the
    true family-wise search volume (Requirement #2).
    """
    m_obs = len(p_values)
    if m_obs == 0:
        return []
    m_tot = max(m_obs, int(total_trials_tested or m_obs))
    padded = list(p_values) + [1.0] * (m_tot - m_obs)
    q_all = benjamini_hochberg_fdr(padded)
    return q_all[:m_obs]
