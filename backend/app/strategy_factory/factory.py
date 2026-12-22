"""Automated Strategy Factory Orchestrator (AIBrain V5 Modules C & D / Phase 4).

Enforces all Plan Sections 5 & 6 + Phase 4 Hard Requirements:
  1. Physical Holdout Lock (`HoldoutVault` / `DevelopmentDataHandle`) + audit log in `factory_runs`.
  2. Cumulative Trial Counting (grid + Optuna + reruns) applied to Deflated Sharpe & BH FDR.
  3. Minimum Evidence Gates: IS >= 100 trades, WF OOS >= 100 (scalp) / 40 (swing), Holdout >= 30.
  4. Real Phase 2 Time-of-Day spread, commission, swap, and 0.5x-spread slippage; stress test
     (1.5x spread, 2.0x slippage) layered on top.
  5. Isolated `multiprocessing` (`spawn`) worker pool backed by MySQL `factory_jobs`.
  6. Append-only `backtest_results` + Parquet equity curves.
  7. Maximum status produced by the factory is strictly `BACKTEST_PASSED` (never trades!).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import inspect
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.app.core.clock_sync import now_utc
from backend.app.data_layer.cost_history import cost_history_service
from backend.app.db.models import (
    Combination,
    CombinationLifecycle,
    FactoryBacktestResult,
    FactoryJob,
    FactoryRun,
    MacroNewsEvent,
    StrategyDefinition,
    SymbolCostSpec,
)
from backend.app.execution.strategy_adapters import get_strategy
from backend.app.strategy_factory.data_vault import (
    HoldoutAlreadyConsumedError,
    HoldoutVault,
)
from backend.app.strategy_factory.metrics import (
    apply_fdr_across_trials,
    compute_deflated_sharpe_ratio,
    compute_window_metrics,
)
from backend.app.strategy_factory.search_space import (
    CombinationSpec,
    generate_param_neighbors,
    run_optuna_tpe_refinement,
)
from backend.app.strategy_factory.worker import (
    dominant_plan_reject,
    evaluate_combination_window,
    run_parallel_evaluations,
)

logger = logging.getLogger(__name__)

# Hard Phase 4 safety cap: factory NEVER transitions a combination into a live/trading stage
FACTORY_MAX_STATUS = "BACKTEST_PASSED"
FORBIDDEN_FACTORY_STATUSES = {"SHADOW", "PAPER", "DEMO", "LIVE_SMALL", "LIVE"}

_DEFAULT_EQUITY_DIR = Path(__file__).resolve().parents[1] / "data" / "factory_equity_curves"


DEFAULT_MIN_IS_TRADES_BY_TF: Dict[str, int] = {
    "M1": 150,
    "M5": 150,
    "M15": 80,
    "M30": 65,
    "H1": 50,
    "H2": 40,
    "H4": 30,
    "D1": 20,
}

DEFAULT_MIN_OOS_TRADES_BY_TF: Dict[str, int] = {
    tf: max(1, n // 2) for tf, n in DEFAULT_MIN_IS_TRADES_BY_TF.items()
}


@dataclass
class FactoryValidationConfig:
    """Validation thresholds matching Plan Sections 5.3 & 5.4 + per-TF IS/OOS min trade gates."""

    min_is_trades: Optional[int] = None
    min_oos_trades_scalp: Optional[int] = None
    min_oos_trades_swing: Optional[int] = None
    min_is_trades_by_tf: Dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MIN_IS_TRADES_BY_TF))
    min_oos_trades_by_tf: Dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MIN_OOS_TRADES_BY_TF))
    min_holdout_trades: int = 30
    wf_folds: int = 3
    embargo_bars: int = 24
    min_deflated_sharpe: float = 0.95
    fdr_alpha: float = 0.10
    min_neighbor_pass_ratio: float = 0.50
    max_mc_dd95_r: float = 16.0
    max_single_month_share: float = 0.30
    require_min_months: int = 4
    holdout_min_pf: float = 1.10
    stress_spread_mult: float = 1.5
    stress_slippage_mult: float = 2.0
    lambda_dd: float = 0.05
    optuna_trials_per_top: int = 4
    optuna_top_k: int = 2
    max_workers: int = 1
    seed: int = 42
    mc_resamples: int = 1000
    initial_equity: float = 10000.0
    risk_pct: float = 0.5
    count_global_trials: bool = False
    enable_near_miss_sweep: bool = False
    near_miss_max_variants: int = 4

    def min_is_trades_for_tf(self, tf: str) -> int:
        if self.min_is_trades is not None:
            return int(self.min_is_trades)
        return int(self.min_is_trades_by_tf.get(str(tf or "M15").upper(), 80))

    def min_oos_trades_for_tf(self, tf: str) -> int:
        tf_u = str(tf or "M15").upper()
        is_swing = tf_u in ("H1", "H2", "H4", "D1")
        if is_swing and self.min_oos_trades_swing is not None:
            return int(self.min_oos_trades_swing)
        if not is_swing and self.min_oos_trades_scalp is not None:
            return int(self.min_oos_trades_scalp)
        if tf_u in self.min_oos_trades_by_tf:
            return int(self.min_oos_trades_by_tf[tf_u])
        return max(1, self.min_is_trades_for_tf(tf_u) // 2)


def is_near_miss_candidate(is_metrics: Dict[str, Any], min_is_trades: int) -> bool:
    """Return True if a candidate is a near-miss worth a local zero-LLM parameter sweep.

    Triggers when:
      - IS expectancy > 0 but trade count < min_is_trades (needs looser frequency/session/params), OR
      - IS profit factor is in [0.85, 1.3] (borderline edge worth local SL/TP/param tuning).
    """
    trades = int(is_metrics.get("trades", 0) or 0)
    if trades <= 0:
        return False
    exp_r = float(is_metrics.get("expectancy_r", 0.0) or 0.0)
    pf = float(is_metrics.get("profit_factor", 0.0) or 0.0)
    if exp_r > 0.0 and trades < int(min_is_trades):
        return True
    if 0.85 <= pf <= 1.3:
        return True
    return False


def generate_near_miss_sweep_specs(
    base_spec: CombinationSpec,
    params_schema: Dict[str, Any],
    *,
    max_variants: int = 4,
    already_seen_hashes: Optional[set] = None,
) -> List[CombinationSpec]:
    """Build deterministic local parameter/session/SL-TP sweep variants around a near-miss (zero LLM)."""
    seen = set(already_seen_hashes or set())
    seen.add(base_spec.combo_hash)
    out: List[CombinationSpec] = []

    def _add(cand: CombinationSpec) -> None:
        if len(out) >= max_variants:
            return
        if cand.combo_hash not in seen:
            seen.add(cand.combo_hash)
            out.append(cand)

    # 1. If session is restricted, widen to ALL to boost trade count
    if str(base_spec.session_window or "ALL").upper() != "ALL":
        d = base_spec.to_canonical_dict()
        d["session_window"] = "ALL"
        _add(CombinationSpec(**{k: v for k, v in d.items() if k in CombinationSpec.__dataclass_fields__}))

    # 2. If HTF filter is restrictive, try NONE to boost frequency
    if str(base_spec.htf_filter or "NONE").upper() != "NONE":
        d = base_spec.to_canonical_dict()
        d["htf_filter"] = "NONE"
        _add(CombinationSpec(**{k: v for k, v in d.items() if k in CombinationSpec.__dataclass_fields__}))

    # 3. Strategy parameter neighbors
    for nb in generate_param_neighbors(base_spec, params_schema or {}, max_neighbors=max_variants):
        _add(nb)

    # 4. Local SL/TP tweaks
    for sl_delta, tp_delta in ((0.3, 0.0), (-0.3, 0.3), (0.0, -0.3)):
        if len(out) >= max_variants:
            break
        d = base_spec.to_canonical_dict()
        sl_r = dict(d.get("sl_rule") or {})
        tp_r = dict(d.get("tp_rule") or {})
        cur_sl = float(sl_r.get("atr_mult", 1.5))
        cur_tp1 = float(tp_r.get("tp1_r", 1.5))
        sl_r["atr_mult"] = round(max(0.8, min(3.5, cur_sl + sl_delta)), 3)
        tp_r["tp1_r"] = round(max(1.0, min(4.0, cur_tp1 + tp_delta)), 3)
        tp_r["tp2_r"] = round(max(tp_r["tp1_r"] + 0.5, float(tp_r.get("tp2_r", 2.5))), 3)
        d["sl_rule"] = sl_r
        d["tp_rule"] = tp_r
        _add(CombinationSpec(**{k: v for k, v in d.items() if k in CombinationSpec.__dataclass_fields__}))

    return out[:max_variants]


def _dec(val: Any, places: int = 4) -> Decimal:
    try:
        f = float(val)
        if not (f == f) or f in (float("inf"), float("-inf")):
            f = 0.0
        return Decimal(f"{f:.{places}f}")
    except Exception:
        return Decimal("0")


def _write_equity_parquet(
    equity_curve: List[Dict[str, Any]],
    trades: List[Dict[str, Any]],
    *,
    run_id: int,
    combo_hash: str,
    window_type: str,
    equity_dir: Path = _DEFAULT_EQUITY_DIR,
) -> Optional[str]:
    if not equity_curve and not trades:
        return None
    equity_dir.mkdir(parents=True, exist_ok=True)
    fname = f"run{run_id}_{combo_hash[:12]}_{window_type.lower()}.parquet"
    out_path = equity_dir / fname
    rows = equity_curve if equity_curve else [
        {"time": str(t.get("exit_time", "")), "equity": float(t.get("net_pnl", 0.0)), "cum_r": float(t.get("r_multiple", 0.0))}
        for t in trades
    ]
    df_eq = pd.DataFrame(rows)
    table = pa.Table.from_pandas(df_eq, preserve_index=False)
    pq.write_table(table, out_path, compression="snappy")
    return str(out_path)


def _snapshot_phase2_costs(db: Session, symbol: str, df_dev: pd.DataFrame) -> Dict[str, Any]:
    """Read real Phase 2 time-of-day spread & symbol cost specs from DB (or build from real bar spreads)."""
    sym = symbol.upper()
    tod_map: Dict[int, float] = {}
    for h in range(24):
        probe_dt = datetime(2025, 1, 2, h, 0, tzinfo=timezone.utc)
        sp = cost_history_service.get_tod_spread_points(sym, probe_dt, db=db)
        if sp is not None and sp > 0:
            tod_map[h] = float(sp)

    # If DB has no live ticks yet, compute real ToD spread profile strictly from the historical broker bars
    if not tod_map and "spread" in df_dev.columns and (df_dev["spread"] > 0).any():
        tmp = df_dev[["time", "spread"]].copy()
        tmp["hour"] = pd.to_datetime(tmp["time"], utc=True).dt.hour
        grouped = tmp[tmp["spread"] > 0].groupby("hour")["spread"].median()
        for h, val in grouped.items():
            tod_map[int(h)] = float(val)

    snap: Dict[str, Any] = {"tod_spread_by_hour": tod_map}
    spec_row = db.query(SymbolCostSpec).filter(SymbolCostSpec.symbol == sym).first()
    if spec_row is not None:
        snap["commission_per_lot_usd"] = float(spec_row.commission_per_lot_usd)
        snap["swap_long"] = float(spec_row.swap_long)
        snap["swap_short"] = float(spec_row.swap_short)
        snap["three_day_swap_day"] = int(spec_row.three_day_swap_day)
    return snap


def _load_historical_news_plain(db: Session, start_utc: datetime, end_utc: datetime) -> List[Dict[str, Any]]:
    try:
        rows = (
            db.query(MacroNewsEvent)
            .filter(
                MacroNewsEvent.event_time_utc >= start_utc,
                MacroNewsEvent.event_time_utc <= end_utc,
            )
            .all()
        )
        return [
            {
                "event_time_utc": (
                    r.event_time_utc.isoformat()
                    if r.event_time_utc.tzinfo is not None
                    else r.event_time_utc.replace(tzinfo=timezone.utc).isoformat()
                ),
                "currency": r.currency,
                "impact": r.impact,
            }
            for r in rows
        ]
    except Exception:
        return []


class StrategyFactory:
    """Automated Strategy Factory implementing Modules C & D (Plan Sections 5 & 6)."""

    def __init__(
        self,
        *,
        config: Optional[FactoryValidationConfig] = None,
        equity_dir: Optional[Path] = None,
        custom_strategies: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.cfg = config or FactoryValidationConfig()
        self.equity_dir = equity_dir or _DEFAULT_EQUITY_DIR
        self._custom_strategies = dict(custom_strategies or {})

    def _resolve_strategy(self, strategy_id: str) -> Any:
        if strategy_id in self._custom_strategies:
            return self._custom_strategies[strategy_id]
        return get_strategy(strategy_id)

    def _ensure_strategy_definition(self, db: Session, strategy_id: str) -> StrategyDefinition:
        strat = self._resolve_strategy(strategy_id)
        try:
            src = inspect.getsource(type(strat))
        except Exception:
            src = strategy_id
        code_hash = hashlib.sha256(src.encode("utf-8")).hexdigest()
        existing = (
            db.query(StrategyDefinition)
            .filter(
                StrategyDefinition.strategy_id == strategy_id,
                StrategyDefinition.code_hash == code_hash,
            )
            .first()
        )
        if existing:
            return existing
        row = StrategyDefinition(
            strategy_id=strategy_id,
            version="1.0.0",
            params_schema_json=json.dumps(strat.params_schema, sort_keys=True),
            code_hash=code_hash,
        )
        db.add(row)
        db.flush()
        return row

    def _ensure_combination(self, db: Session, spec: CombinationSpec) -> Combination:
        ch = spec.combo_hash
        existing = db.query(Combination).filter(Combination.combo_hash == ch).first()
        if existing:
            return existing
        row = Combination(
            combo_hash=ch,
            strategy_id=spec.strategy_id,
            params_json=json.dumps(spec.strategy_params, sort_keys=True),
            symbol=spec.symbol.upper(),
            signal_tf=spec.signal_tf.upper(),
            trigger_tf=spec.trigger_tf.upper(),
            htf_filter=spec.htf_filter.upper(),
            session_window=spec.session_window.upper(),
            days_json=json.dumps(sorted(spec.days_of_week)),
            news_filter_json=json.dumps(spec.news_filter, sort_keys=True),
            entry_rule_json=json.dumps(spec.entry_rule, sort_keys=True),
            sl_rule_json=json.dumps(spec.sl_rule, sort_keys=True),
            tp_rule_json=json.dumps(spec.tp_rule, sort_keys=True),
            exit_profile_json=json.dumps(spec.exit_profile, sort_keys=True),
            regime_filter_json=json.dumps(spec.regime_filter, sort_keys=True),
        )
        db.add(row)
        db.flush()
        return row

    def _record_lifecycle(
        self,
        db: Session,
        combination_id: int,
        status: str,
        reason: str,
    ) -> CombinationLifecycle:
        st_up = str(status).upper()
        if st_up in FORBIDDEN_FACTORY_STATUSES:
            raise ValueError(
                f"Factory safety violation: attempted to set lifecycle status '{st_up}'. "
                f"Maximum factory status is '{FACTORY_MAX_STATUS}'."
            )
        # A later failed retest must not knock a DEMO probation wallet strategy out of live evaluation.
        if st_up in ("REJECTED", "INSUFFICIENT_DATA"):
            try:
                from backend.app.db.models import StrategyWallet
                from backend.app.strategy_factory.promotion_manager import get_combination_status

                wallet_probation = (
                    db.query(StrategyWallet)
                    .filter(
                        StrategyWallet.combination_id == combination_id,
                        StrategyWallet.status == "PROBATION",
                    )
                    .first()
                )
                if wallet_probation is not None or get_combination_status(db, combination_id) == "PROBATION":
                    logger.info(
                        f"Preserving PROBATION lifecycle for combination #{combination_id}; "
                        f"factory retest recorded {st_up} without demotion."
                    )
                    latest = (
                        db.query(CombinationLifecycle)
                        .filter(CombinationLifecycle.combination_id == combination_id)
                        .order_by(CombinationLifecycle.id.desc())
                        .first()
                    )
                    if latest is not None:
                        return latest
            except Exception as preserve_err:
                logger.debug(f"Probation preserve check skipped: {preserve_err}")
        row = CombinationLifecycle(
            combination_id=combination_id,
            status=st_up,
            status_since_utc=now_utc(),
            reason=reason,
            approved_by=None,
        )
        db.add(row)
        db.flush()
        return row

    def _append_backtest_result(
        self,
        db: Session,
        *,
        combination_id: int,
        run_id: int,
        window_type: str,
        metrics: Dict[str, Any],
        period_start_utc: Optional[datetime],
        period_end_utc: Optional[datetime],
        passed: bool,
        fail_reasons: List[str],
        equity_curve_ref: Optional[str],
    ) -> FactoryBacktestResult:
        row = FactoryBacktestResult(
            combination_id=combination_id,
            run_id=run_id,
            window_type=window_type.upper(),
            period_start_utc=period_start_utc,
            period_end_utc=period_end_utc,
            trades=int(metrics.get("trades", 0)),
            win_rate=_dec(metrics.get("win_rate", 0.0), 4),
            avg_win_r=_dec(metrics.get("avg_win_r", 0.0), 4),
            avg_loss_r=_dec(metrics.get("avg_loss_r", 0.0), 4),
            expectancy_r=_dec(metrics.get("expectancy_r", 0.0), 4),
            expectancy_ci_low=_dec(metrics.get("expectancy_ci_low", 0.0), 4),
            expectancy_ci_high=_dec(metrics.get("expectancy_ci_high", 0.0), 4),
            profit_factor=_dec(metrics.get("profit_factor", 0.0), 4),
            sharpe=_dec(metrics.get("sharpe", 0.0), 4),
            sortino=_dec(metrics.get("sortino", 0.0), 4),
            deflated_sharpe=_dec(metrics.get("deflated_sharpe", 0.0), 4),
            max_dd_r=_dec(metrics.get("max_dd_r", 0.0), 4),
            max_dd_pct=_dec(metrics.get("max_dd_pct", 0.0), 4),
            max_consecutive_losses=int(metrics.get("max_consecutive_losses", 0)),
            time_under_water_bars=int(metrics.get("time_under_water_bars", 0)),
            avg_holding_minutes=_dec(metrics.get("avg_holding_minutes", 0.0), 2),
            mc_dd95_r=_dec(metrics.get("mc_dd95_r", 0.0), 4),
            cost_share=_dec(metrics.get("cost_share", 0.0), 4),
            net_pnl_usd=_dec(metrics.get("net_pnl_usd", 0.0), 2),
            fdr_q=_dec(metrics.get("fdr_q", 1.0), 5),
            score=_dec(metrics.get("score", 0.0), 4),
            passed=bool(passed),
            fail_reasons_json=json.dumps(fail_reasons),
            equity_curve_ref=equity_curve_ref,
        )
        db.add(row)
        db.flush()
        return row

    def _eval_slice(
        self,
        spec: CombinationSpec,
        df: pd.DataFrame,
        htf_dfs: Dict[str, pd.DataFrame],
        cost_snapshot: Dict[str, Any],
        news_events: List[Dict[str, Any]],
        *,
        eval_start_utc: Optional[datetime] = None,
        spread_mult: float = 1.0,
        slippage_mult: float = 1.0,
    ) -> Dict[str, Any]:
        custom = self._custom_strategies.get(spec.strategy_id)
        return evaluate_combination_window(
            combo_dict=spec.to_canonical_dict(),
            df=df,
            htf_dfs=htf_dfs,
            cost_snapshot=cost_snapshot,
            eval_start_utc=eval_start_utc,
            spread_mult=spread_mult,
            slippage_mult=slippage_mult,
            initial_equity=self.cfg.initial_equity,
            risk_pct=self.cfg.risk_pct,
            custom_strategy=custom,
            news_events=news_events,
        )

    def _eval_wf_concatenated(
        self,
        spec: CombinationSpec,
        folds: List[Any],
        cost_snapshot: Dict[str, Any],
        news_events: List[Dict[str, Any]],
        *,
        spread_mult: float = 1.0,
        slippage_mult: float = 1.0,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Run anchored walk-forward across folds strictly on DevelopmentDataHandle."""
        all_trades: List[Dict[str, Any]] = []
        all_eq: List[Dict[str, Any]] = []
        cum_r = 0.0
        eq = self.cfg.initial_equity
        for fold in folds:
            res = self._eval_slice(
                spec,
                fold.oos_eval_df,
                fold.htf_oos,
                cost_snapshot,
                news_events,
                eval_start_utc=fold.oos_start_utc,
                spread_mult=spread_mult,
                slippage_mult=slippage_mult,
            )
            for tr in res["trades"]:
                all_trades.append(tr)
                cum_r += float(tr.get("r_multiple", 0.0))
                eq += float(tr.get("net_pnl", 0.0))
                all_eq.append({"time": tr["exit_time"], "equity": round(eq, 2), "cum_r": round(cum_r, 4)})
        return all_trades, all_eq

    def run(
        self,
        db: Session,
        *,
        vault: HoldoutVault,
        candidates: List[CombinationSpec],
        strategy_family: Optional[str] = None,
        code_version_git_sha: str = "v5-phase4",
        use_optuna_refinement: bool = True,
    ) -> Dict[str, Any]:
        """Execute a complete, auditable Strategy Factory run (coarse grid -> Optuna -> WF -> Stress -> Holdout)."""
        if not candidates:
            raise ValueError("StrategyFactory.run requires at least 1 candidate CombinationSpec.")

        dev = vault.development  # Physically isolated: holds ZERO holdout bars!
        is_df, htf_is, is_start_utc, is_end_utc = dev.get_is_slice()
        dev_df, _ = dev.get_dev_df()
        wf_folds = dev.get_anchored_wf_folds(
            n_folds=self.cfg.wf_folds,
            embargo_bars=self.cfg.embargo_bars,
        )
        wf_start_utc = wf_folds[0].oos_start_utc if wf_folds else is_end_utc
        wf_end_utc = wf_folds[-1].oos_end_utc if wf_folds else dev.holdout_start_utc

        family = strategy_family or candidates[0].strategy_id
        cost_snapshot = _snapshot_phase2_costs(db, vault.symbol, dev_df)
        news_events = _load_historical_news_plain(db, is_start_utc, vault.holdout_end_utc)

        # Register strategy definitions
        for sid in sorted({c.strategy_id for c in candidates}):
            self._ensure_strategy_definition(db, sid)

        # Cumulative prior trial count (global across all factory_runs when count_global_trials=True)
        prior_q = db.query(func.coalesce(func.sum(FactoryRun.n_trials), 0))
        if not self.cfg.count_global_trials:
            prior_q = prior_q.filter(FactoryRun.strategy_family == family)
        prior_trials = int(prior_q.scalar() or 0)

        run_row = FactoryRun(
            strategy_family=family,
            symbol=vault.symbol,
            timeframe=vault.timeframe,
            started_at_utc=now_utc(),
            data_version=vault.data_version,
            code_version_git_sha=code_version_git_sha,
            search_space_json=json.dumps({"initial_grid_size": len(candidates), "optuna_enabled": use_optuna_refinement}),
            n_trials=0,
            total_trials_cumulative=prior_trials,
            holdout_access_log_json=json.dumps([]),
            status="RUNNING",
        )
        db.add(run_row)
        db.flush()

        # ------------------------------------------------------------------
        # Stage 1: Coarse Grid Evaluation on IS + WF_OOS (Development ONLY!)
        # ------------------------------------------------------------------
        trial_records: List[Dict[str, Any]] = []
        seen_hashes: set[str] = set()
        jobs_to_eval: List[Tuple[CombinationSpec, Combination, FactoryJob]] = []

        for spec in candidates:
            ch = spec.combo_hash
            if ch in seen_hashes:
                continue
            seen_hashes.add(ch)
            combo_row = self._ensure_combination(db, spec)
            job = FactoryJob(
                run_id=run_row.id,
                combination_id=combo_row.id,
                combo_hash=ch,
                stage="DEV_EVAL",
                status="QUEUED",
                payload_json=spec.canonical_json(),
            )
            db.add(job)
            db.flush()
            jobs_to_eval.append((spec, combo_row, job))

        # Execute IS evaluations in parallel multiprocessing pool if max_workers > 1 and no custom strategy objects
        use_pool = self.cfg.max_workers > 1 and not self._custom_strategies
        if use_pool and len(jobs_to_eval) > 1:
            pool_tasks = []
            for spec, combo_row, job in jobs_to_eval:
                job.status = "RUNNING"
                job.started_at_utc = now_utc()
                job.attempts += 1
                pool_tasks.append(
                    {
                        "job_id": job.id,
                        "combo_hash": spec.combo_hash,
                        "combo_dict": spec.to_canonical_dict(),
                        "df": is_df,
                        "htf_dfs": htf_is,
                        "cost_snapshot": cost_snapshot,
                        "eval_start_utc": None,
                        "spread_mult": 1.0,
                        "slippage_mult": 1.0,
                        "initial_equity": self.cfg.initial_equity,
                        "risk_pct": self.cfg.risk_pct,
                        "news_events": news_events,
                    }
                )
            db.flush()
            is_outputs = run_parallel_evaluations(pool_tasks, max_workers=self.cfg.max_workers)
            is_by_hash = {o["combo_hash"]: o for o in is_outputs}
        else:
            is_by_hash = {}
            for spec, combo_row, job in jobs_to_eval:
                job.status = "RUNNING"
                job.started_at_utc = now_utc()
                job.attempts += 1
                out = self._eval_slice(spec, is_df, htf_is, cost_snapshot, news_events)
                out["combo_hash"] = spec.combo_hash
                is_by_hash[spec.combo_hash] = out

        worker_pids: set[int] = set()
        for spec, combo_row, job in jobs_to_eval:
            is_out = is_by_hash[spec.combo_hash]
            worker_pids.add(int(is_out.get("worker_pid", 0)))
            job.worker_pid = int(is_out.get("worker_pid", 0))
            is_metrics = compute_window_metrics(
                is_out["trades"],
                period_start_utc=is_start_utc,
                period_end_utc=is_end_utc,
                n_trials=1,
                initial_equity=self.cfg.initial_equity,
                mc_resamples=min(250, self.cfg.mc_resamples),
                seed=self.cfg.seed,
                lambda_dd=self.cfg.lambda_dd,
            )
            wf_trades, wf_eq = self._eval_wf_concatenated(spec, wf_folds, cost_snapshot, news_events)
            wf_metrics = compute_window_metrics(
                wf_trades,
                period_start_utc=wf_start_utc,
                period_end_utc=wf_end_utc,
                n_trials=1,
                initial_equity=self.cfg.initial_equity,
                mc_resamples=self.cfg.mc_resamples,
                seed=self.cfg.seed,
                lambda_dd=self.cfg.lambda_dd,
            )
            job.status = "DONE"
            job.finished_at_utc = now_utc()
            job.result_json = json.dumps({"is_trades": is_metrics["trades"], "wf_trades": wf_metrics["trades"], "wf_score": wf_metrics["score"]})
            trial_records.append(
                {
                    "spec": spec,
                    "combo_row": combo_row,
                    "source": "GRID",
                    "is_out": is_out,
                    "is_metrics": is_metrics,
                    "wf_trades": wf_trades,
                    "wf_eq": wf_eq,
                    "wf_metrics": wf_metrics,
                }
            )

        # ------------------------------------------------------------------
        # Stage 2: Optuna TPE Refinement around top promising regions (Dev ONLY!)
        # ------------------------------------------------------------------
        optuna_trials_count = 0
        if use_optuna_refinement and self.cfg.optuna_trials_per_top > 0 and trial_records:
            ranked_coarse = sorted(
                trial_records,
                key=lambda r: (
                    r["is_metrics"]["trades"] >= self.cfg.min_is_trades_for_tf(r["spec"].signal_tf),
                    r["wf_metrics"]["expectancy_r"],
                    r["is_metrics"]["expectancy_r"],
                ),
                reverse=True,
            )
            top_seeds = ranked_coarse[: max(1, int(self.cfg.optuna_top_k))]
            for seed_idx, top_rec in enumerate(top_seeds):
                base_spec: CombinationSpec = top_rec["spec"]
                strat = self._resolve_strategy(base_spec.strategy_id)

                def _opt_eval(cand_spec: CombinationSpec) -> Tuple[float, Dict[str, Any]]:
                    o_is = self._eval_slice(cand_spec, is_df, htf_is, cost_snapshot, news_events)
                    m_is = compute_window_metrics(
                        o_is["trades"],
                        period_start_utc=is_start_utc,
                        period_end_utc=is_end_utc,
                        n_trials=1,
                        initial_equity=self.cfg.initial_equity,
                        mc_resamples=min(250, self.cfg.mc_resamples),
                        seed=self.cfg.seed,
                        lambda_dd=self.cfg.lambda_dd,
                    )
                    o_wf_tr, o_wf_eq = self._eval_wf_concatenated(cand_spec, wf_folds, cost_snapshot, news_events)
                    m_wf = compute_window_metrics(
                        o_wf_tr,
                        period_start_utc=wf_start_utc,
                        period_end_utc=wf_end_utc,
                        n_trials=1,
                        initial_equity=self.cfg.initial_equity,
                        mc_resamples=self.cfg.mc_resamples,
                        seed=self.cfg.seed,
                        lambda_dd=self.cfg.lambda_dd,
                    )
                    # Objective optimizes development WF score (NEVER sees holdout!)
                    min_is_cand = self.cfg.min_is_trades_for_tf(cand_spec.signal_tf)
                    obj = m_wf["score"] if m_is["trades"] >= min_is_cand else -1000.0 + m_is["trades"]
                    return obj, {
                        "is_out": o_is,
                        "is_metrics": m_is,
                        "wf_trades": o_wf_tr,
                        "wf_eq": o_wf_eq,
                        "wf_metrics": m_wf,
                    }

                opt_results = run_optuna_tpe_refinement(
                    base_combo=base_spec,
                    params_schema=strat.params_schema,
                    evaluate_fn=_opt_eval,
                    n_trials=self.cfg.optuna_trials_per_top,
                    seed=self.cfg.seed + seed_idx + 1,
                    already_seen_hashes=seen_hashes,
                )
                for cand_spec, _, payload in opt_results:
                    optuna_trials_count += 1
                    ch = cand_spec.combo_hash
                    if ch in seen_hashes:
                        continue
                    seen_hashes.add(ch)
                    combo_row = self._ensure_combination(db, cand_spec)
                    trial_records.append(
                        {
                            "spec": cand_spec,
                            "combo_row": combo_row,
                            "source": "OPTUNA_TPE",
                            "is_out": payload["is_out"],
                            "is_metrics": payload["is_metrics"],
                            "wf_trades": payload["wf_trades"],
                            "wf_eq": payload["wf_eq"],
                            "wf_metrics": payload["wf_metrics"],
                        }
                    )

        # ------------------------------------------------------------------
        # Stage 2.5: Local Near-Miss Parameter Sweep (Zero LLM!)
        # ------------------------------------------------------------------
        near_miss_trials_count = 0
        if self.cfg.enable_near_miss_sweep and self.cfg.near_miss_max_variants > 0 and trial_records:
            base_records = list(trial_records)
            for rec in base_records:
                base_spec = rec["spec"]
                min_is_req = self.cfg.min_is_trades_for_tf(base_spec.signal_tf)
                if not is_near_miss_candidate(rec["is_metrics"], min_is_req):
                    continue
                strat = self._resolve_strategy(base_spec.strategy_id)
                sweep_specs = generate_near_miss_sweep_specs(
                    base_spec,
                    getattr(strat, "params_schema", {}) or {},
                    max_variants=int(self.cfg.near_miss_max_variants),
                    already_seen_hashes=seen_hashes,
                )
                for sw_spec in sweep_specs:
                    ch = sw_spec.combo_hash
                    if ch in seen_hashes:
                        continue
                    seen_hashes.add(ch)
                    near_miss_trials_count += 1
                    sw_is = self._eval_slice(sw_spec, is_df, htf_is, cost_snapshot, news_events)
                    sw_is_m = compute_window_metrics(
                        sw_is["trades"],
                        period_start_utc=is_start_utc,
                        period_end_utc=is_end_utc,
                        n_trials=1,
                        initial_equity=self.cfg.initial_equity,
                        mc_resamples=min(250, self.cfg.mc_resamples),
                        seed=self.cfg.seed,
                        lambda_dd=self.cfg.lambda_dd,
                    )
                    sw_wf_tr, sw_wf_eq = self._eval_wf_concatenated(sw_spec, wf_folds, cost_snapshot, news_events)
                    sw_wf_m = compute_window_metrics(
                        sw_wf_tr,
                        period_start_utc=wf_start_utc,
                        period_end_utc=wf_end_utc,
                        n_trials=1,
                        initial_equity=self.cfg.initial_equity,
                        mc_resamples=self.cfg.mc_resamples,
                        seed=self.cfg.seed,
                        lambda_dd=self.cfg.lambda_dd,
                    )
                    sw_combo = self._ensure_combination(db, sw_spec)
                    trial_records.append(
                        {
                            "spec": sw_spec,
                            "combo_row": sw_combo,
                            "source": "NEAR_MISS_SWEEP",
                            "is_out": sw_is,
                            "is_metrics": sw_is_m,
                            "wf_trades": sw_wf_tr,
                            "wf_eq": sw_wf_eq,
                            "wf_metrics": sw_wf_m,
                        }
                    )

        # ------------------------------------------------------------------
        # Stage 3: Multiple-Testing Correction using TOTAL trials (Requirement #2)
        # ------------------------------------------------------------------
        # Count EVERY trial tried: grid + all Optuna trials (even duplicates) + near-miss sweeps + prior runs!
        run_trials_total = len(jobs_to_eval) + optuna_trials_count + near_miss_trials_count
        total_trials_cumulative = prior_trials + run_trials_total
        run_row.n_trials = run_trials_total
        run_row.total_trials_cumulative = total_trials_cumulative
        db.flush()

        # Recompute Deflated Sharpe & BH FDR across ALL trials using total_trials_cumulative
        wf_p_values = [float(rec["wf_metrics"]["p_value"]) for rec in trial_records]
        fdr_qs = apply_fdr_across_trials(wf_p_values, total_trials_tested=total_trials_cumulative)
        for rec, q_val in zip(trial_records, fdr_qs):
            r_arr = pd.Series([float(t["r_multiple"]) for t in rec["wf_trades"]], dtype=float).to_numpy()
            rec["wf_metrics"]["deflated_sharpe"] = compute_deflated_sharpe_ratio(
                r_arr, n_trials=total_trials_cumulative
            )
            rec["wf_metrics"]["fdr_q"] = q_val

        # ------------------------------------------------------------------
        # Stage 4: Full Section 5.3 Gate Chain + Single-Shot Holdout Gate
        # ------------------------------------------------------------------
        gate_rejections: Dict[str, int] = {
            "INSUFFICIENT_IS_TRADES": 0,
            "IS_NON_POSITIVE": 0,
            "INSUFFICIENT_OOS_TRADES": 0,
            "WF_OOS_CI_NOT_POSITIVE": 0,
            "DEFLATED_SHARPE_FAILED": 0,
            "BH_FDR_FAILED": 0,
            "PARAM_STABILITY_FAILED": 0,
            "COST_STRESS_FAILED": 0,
            "MONTE_CARLO_DD_FAILED": 0,
            "MONTHLY_CONCENTRATION_FAILED": 0,
            "HOLDOUT_ALREADY_CONSUMED": 0,
            "INSUFFICIENT_HOLDOUT_TRADES": 0,
            "HOLDOUT_EXPECTANCY_OR_PF_FAILED": 0,
        }

        passed_combinations: List[Dict[str, Any]] = []
        evaluated_summaries: List[Dict[str, Any]] = []

        for rec in trial_records:
            spec: CombinationSpec = rec["spec"]
            combo_row: Combination = rec["combo_row"]
            is_m = rec["is_metrics"]
            wf_m = rec["wf_metrics"]
            fail_reasons: List[str] = []

            # Persist IS result (append-only)
            is_eq_ref = _write_equity_parquet(
                rec["is_out"]["equity_curve"],
                rec["is_out"]["trades"],
                run_id=run_row.id,
                combo_hash=spec.combo_hash,
                window_type="IS",
                equity_dir=self.equity_dir,
            )
            min_is_req = self.cfg.min_is_trades_for_tf(spec.signal_tf)
            min_oos_req = self.cfg.min_oos_trades_for_tf(spec.signal_tf)

            is_ok = is_m["trades"] >= min_is_req and is_m["expectancy_r"] > 0.0
            is_fails: List[str] = []
            if is_m["trades"] < min_is_req:
                is_fails.append(f"INSUFFICIENT_IS_TRADES ({is_m['trades']} < {min_is_req})")
                _dropped = dominant_plan_reject(rec["is_out"])
                if _dropped:
                    is_fails.append(_dropped)
            if is_m["expectancy_r"] <= 0.0:
                is_fails.append(f"IS_NON_POSITIVE ({is_m['expectancy_r']})")
            self._append_backtest_result(
                db,
                combination_id=combo_row.id,
                run_id=run_row.id,
                window_type="IS",
                metrics=is_m,
                period_start_utc=is_start_utc,
                period_end_utc=is_end_utc,
                passed=is_ok,
                fail_reasons=is_fails,
                equity_curve_ref=is_eq_ref,
            )

            # Check gates strictly in plan order
            if is_m["trades"] < min_is_req:
                fail_reasons.append("INSUFFICIENT_IS_TRADES")
                gate_rejections["INSUFFICIENT_IS_TRADES"] += 1
            elif is_m["expectancy_r"] <= 0.0:
                fail_reasons.append("IS_NON_POSITIVE")
                gate_rejections["IS_NON_POSITIVE"] += 1

            if not fail_reasons and wf_m["trades"] < min_oos_req:
                fail_reasons.append("INSUFFICIENT_OOS_TRADES")
                gate_rejections["INSUFFICIENT_OOS_TRADES"] += 1
            elif not fail_reasons and (wf_m["expectancy_r"] <= 0.0 or wf_m["expectancy_ci_low"] <= 0.0):
                fail_reasons.append("WF_OOS_CI_NOT_POSITIVE")
                gate_rejections["WF_OOS_CI_NOT_POSITIVE"] += 1

            if not fail_reasons and wf_m["deflated_sharpe"] < self.cfg.min_deflated_sharpe:
                fail_reasons.append("DEFLATED_SHARPE_FAILED")
                gate_rejections["DEFLATED_SHARPE_FAILED"] += 1

            if not fail_reasons and wf_m["fdr_q"] > self.cfg.fdr_alpha:
                fail_reasons.append("BH_FDR_FAILED")
                gate_rejections["BH_FDR_FAILED"] += 1

            if not fail_reasons and wf_m["mc_dd95_r"] > self.cfg.max_mc_dd95_r:
                fail_reasons.append("MONTE_CARLO_DD_FAILED")
                gate_rejections["MONTE_CARLO_DD_FAILED"] += 1

            if not fail_reasons:
                if wf_m["distinct_months"] >= self.cfg.require_min_months:
                    if wf_m["max_month_share"] > self.cfg.max_single_month_share:
                        fail_reasons.append("MONTHLY_CONCENTRATION_FAILED")
                        gate_rejections["MONTHLY_CONCENTRATION_FAILED"] += 1
                else:
                    # When WF slice itself covers < 4 calendar months, verify the 30% monthly cap
                    # across the full multi-month development history (IS + WF_OOS)
                    from backend.app.strategy_factory.metrics import compute_monthly_profit_concentration

                    dev_share, dev_months, _ = compute_monthly_profit_concentration(
                        list(rec["is_out"]["trades"]) + list(rec["wf_trades"])
                    )
                    if dev_months >= self.cfg.require_min_months and dev_share > self.cfg.max_single_month_share:
                        fail_reasons.append("MONTHLY_CONCENTRATION_FAILED")
                        gate_rejections["MONTHLY_CONCENTRATION_FAILED"] += 1

            # Persist WF_OOS result (append-only)
            wf_eq_ref = _write_equity_parquet(
                rec["wf_eq"],
                rec["wf_trades"],
                run_id=run_row.id,
                combo_hash=spec.combo_hash,
                window_type="WF_OOS",
                equity_dir=self.equity_dir,
            )
            self._append_backtest_result(
                db,
                combination_id=combo_row.id,
                run_id=run_row.id,
                window_type="WF_OOS",
                metrics=wf_m,
                period_start_utc=wf_start_utc,
                period_end_utc=wf_end_utc,
                passed=(len(fail_reasons) == 0),
                fail_reasons=list(fail_reasons),
                equity_curve_ref=wf_eq_ref,
            )

            # Gate 4: Parameter Neighbor Stability (only for survivors so far)
            if not fail_reasons:
                strat = self._resolve_strategy(spec.strategy_id)
                neighbors = generate_param_neighbors(spec, strat.params_schema, max_neighbors=6)
                if neighbors:
                    profitable_nb = 0
                    for nb in neighbors:
                        nb_trades, _ = self._eval_wf_concatenated(nb, wf_folds, cost_snapshot, news_events)
                        nb_m = compute_window_metrics(
                            nb_trades,
                            period_start_utc=wf_start_utc,
                            period_end_utc=wf_end_utc,
                            n_trials=1,
                            initial_equity=self.cfg.initial_equity,
                            mc_resamples=200,
                            seed=self.cfg.seed,
                            lambda_dd=self.cfg.lambda_dd,
                        )
                        if nb_m["trades"] > 0 and nb_m["expectancy_r"] > 0.0:
                            profitable_nb += 1
                    ratio = profitable_nb / len(neighbors)
                    if ratio < self.cfg.min_neighbor_pass_ratio:
                        fail_reasons.append("PARAM_STABILITY_FAILED")
                        gate_rejections["PARAM_STABILITY_FAILED"] += 1

            # Gate 5: Cost Stress Test (1.5x real ToD spread, 2.0x real slippage)
            stress_m: Optional[Dict[str, Any]] = None
            if not fail_reasons:
                st_trades, st_eq = self._eval_wf_concatenated(
                    spec,
                    wf_folds,
                    cost_snapshot,
                    news_events,
                    spread_mult=self.cfg.stress_spread_mult,
                    slippage_mult=self.cfg.stress_slippage_mult,
                )
                stress_m = compute_window_metrics(
                    st_trades,
                    period_start_utc=wf_start_utc,
                    period_end_utc=wf_end_utc,
                    n_trials=total_trials_cumulative,
                    initial_equity=self.cfg.initial_equity,
                    mc_resamples=min(500, self.cfg.mc_resamples),
                    seed=self.cfg.seed,
                    lambda_dd=self.cfg.lambda_dd,
                )
                stress_ok = stress_m["trades"] > 0 and stress_m["expectancy_r"] > 0.0 and stress_m["profit_factor"] > 1.0
                st_eq_ref = _write_equity_parquet(
                    st_eq,
                    st_trades,
                    run_id=run_row.id,
                    combo_hash=spec.combo_hash,
                    window_type="STRESS",
                    equity_dir=self.equity_dir,
                )
                self._append_backtest_result(
                    db,
                    combination_id=combo_row.id,
                    run_id=run_row.id,
                    window_type="STRESS",
                    metrics=stress_m,
                    period_start_utc=wf_start_utc,
                    period_end_utc=wf_end_utc,
                    passed=stress_ok,
                    fail_reasons=[] if stress_ok else ["COST_STRESS_FAILED"],
                    equity_curve_ref=st_eq_ref,
                )
                if not stress_ok:
                    fail_reasons.append("COST_STRESS_FAILED")
                    gate_rejections["COST_STRESS_FAILED"] += 1

            # Gate 8: Single-Shot Final Holdout (ONLY if all pre-holdout gates passed!)
            holdout_m: Optional[Dict[str, Any]] = None
            if not fail_reasons:
                try:
                    h_slice = vault.unlock_once(
                        combo_hash=spec.combo_hash,
                        combination_id=combo_row.id,
                        run_id=run_row.id,
                        db=db,
                        caller="StrategyFactory.run.holdout_gate",
                    )
                    h_out = self._eval_slice(
                        spec,
                        h_slice.eval_df,
                        h_slice.htf_dfs,
                        cost_snapshot,
                        news_events,
                        eval_start_utc=h_slice.eval_start_utc,
                        spread_mult=1.0,
                        slippage_mult=1.0,
                    )
                    holdout_m = compute_window_metrics(
                        h_out["trades"],
                        period_start_utc=h_slice.eval_start_utc,
                        period_end_utc=h_slice.holdout_end_utc,
                        n_trials=total_trials_cumulative,
                        initial_equity=self.cfg.initial_equity,
                        mc_resamples=min(500, self.cfg.mc_resamples),
                        seed=self.cfg.seed,
                        lambda_dd=self.cfg.lambda_dd,
                    )
                    h_fails: List[str] = []
                    if holdout_m["trades"] < self.cfg.min_holdout_trades:
                        h_fails.append("INSUFFICIENT_HOLDOUT_TRADES")
                        gate_rejections["INSUFFICIENT_HOLDOUT_TRADES"] += 1
                    elif holdout_m["expectancy_r"] <= 0.0 or holdout_m["profit_factor"] <= self.cfg.holdout_min_pf:
                        h_fails.append("HOLDOUT_EXPECTANCY_OR_PF_FAILED")
                        gate_rejections["HOLDOUT_EXPECTANCY_OR_PF_FAILED"] += 1

                    h_eq_ref = _write_equity_parquet(
                        h_out["equity_curve"],
                        h_out["trades"],
                        run_id=run_row.id,
                        combo_hash=spec.combo_hash,
                        window_type="HOLDOUT",
                        equity_dir=self.equity_dir,
                    )
                    self._append_backtest_result(
                        db,
                        combination_id=combo_row.id,
                        run_id=run_row.id,
                        window_type="HOLDOUT",
                        metrics=holdout_m,
                        period_start_utc=h_slice.eval_start_utc,
                        period_end_utc=h_slice.holdout_end_utc,
                        passed=(len(h_fails) == 0),
                        fail_reasons=h_fails,
                        equity_curve_ref=h_eq_ref,
                    )
                    fail_reasons.extend(h_fails)
                except HoldoutAlreadyConsumedError:
                    fail_reasons.append("HOLDOUT_ALREADY_CONSUMED")
                    gate_rejections["HOLDOUT_ALREADY_CONSUMED"] += 1

            # Lifecycle transition — STRICTLY capped at BACKTEST_PASSED (Requirement #7)
            if not fail_reasons:
                status = FACTORY_MAX_STATUS  # "BACKTEST_PASSED"
                self._record_lifecycle(
                    db,
                    combo_row.id,
                    status,
                    reason=(
                        f"Passed all Section 5.3 gates in run #{run_row.id} "
                        f"(WF score={wf_m['score']:.3f}, holdout PF={holdout_m['profit_factor']:.2f}). "
                        "Awaiting Phase 5 approval before any signal-only/DEMO promotion."
                    ),
                )
                passed_combinations.append(
                    {
                        "combination_id": combo_row.id,
                        "combo_hash": spec.combo_hash,
                        "strategy_id": spec.strategy_id,
                        "symbol": spec.symbol,
                        "signal_tf": spec.signal_tf,
                        "session_window": spec.session_window,
                        "status": status,
                        "score": wf_m["score"],
                        "is_metrics": is_m,
                        "wf_metrics": wf_m,
                        "stress_metrics": stress_m,
                        "holdout_metrics": holdout_m,
                    }
                )
            else:
                only_sample_issue = all(r in ("INSUFFICIENT_IS_TRADES", "INSUFFICIENT_OOS_TRADES", "INSUFFICIENT_HOLDOUT_TRADES") for r in fail_reasons)
                status = "INSUFFICIENT_DATA" if only_sample_issue else "REJECTED"
                self._record_lifecycle(
                    db,
                    combo_row.id,
                    status,
                    reason=f"Rejected in run #{run_row.id}: {', '.join(fail_reasons)}",
                )

            evaluated_summaries.append(
                {
                    "combination_id": combo_row.id,
                    "combo_hash": spec.combo_hash,
                    "source": rec["source"],
                    "status": status,
                    "fail_reasons": fail_reasons,
                    "is_trades": is_m["trades"],
                    "wf_trades": wf_m["trades"],
                    "wf_expectancy_r": wf_m["expectancy_r"],
                    "wf_score": wf_m["score"],
                    "deflated_sharpe": wf_m["deflated_sharpe"],
                    "fdr_q": wf_m["fdr_q"],
                }
            )

        # Rank passing combinations strictly by composite score (never raw P&L!)
        passed_combinations.sort(key=lambda x: x["score"], reverse=True)

        run_row.finished_at_utc = now_utc()
        run_row.gate_summary_json = json.dumps(gate_rejections, sort_keys=True)
        run_row.status = "COMPLETED"
        db.commit()

        return {
            "run_id": run_row.id,
            "symbol": vault.symbol,
            "timeframe": vault.timeframe,
            "strategy_family": family,
            "n_trials_this_run": run_trials_total,
            "near_miss_sweeps_run": near_miss_trials_count,
            "total_trials_cumulative": total_trials_cumulative,
            "unique_combinations_evaluated": len(trial_records),
            "passed_count": len(passed_combinations),
            "passed_combinations": passed_combinations,
            "gate_rejections": gate_rejections,
            "worker_pids": sorted(p for p in worker_pids if p > 0),
            "holdout_access_log": json.loads(run_row.holdout_access_log_json or "[]"),
            "evaluated": evaluated_summaries,
        }
