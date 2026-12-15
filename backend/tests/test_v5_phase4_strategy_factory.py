"""AIBrain V5 Phase 4 — Automated Strategy Factory & Results DB Acceptance Tests.

Verifies ALL Phase 4 requirements:
  1. AST Isolation Tests:
     - Production `backend/app/` NEVER imports `backend.tests` or `synthetic_generators`.
     - `backend/app/strategy_factory/worker.py` NEVER imports `mt5_actor`, `order_executor`,
       `MetaTrader5`, `backend.app.mt5_bridge`, `backend.app.db.session`, or `backend.app.db.models`.
  2. Physical Holdout Lock & Single-Shot Enforcement:
     - `DevelopmentDataHandle` physically has ZERO holdout bars & no reference to holdout.
     - `HoldoutVault.unlock_once()` logs every access in `factory_runs.holdout_access_log_json`.
     - Second holdout unlock for the same `combo_hash` raises `HoldoutAlreadyConsumedError`
       (both in-session and across fresh vaults against MySQL).
  3. Cumulative Trial Counting (grid + Optuna + reruns) applied to DSR & BH FDR.
  4. Minimum Evidence Gate: <100 IS trades or <30 holdout trades always rejected regardless of score.
  5. Real Phase 2 Costs (ToD spread, commission, swap) & 1.5x/2.0x stress multiplier on top.
  6. Multiprocessing `spawn` Worker Pool runs in isolated subprocesses (`worker_pid != os.getpid()`).
  7. Pure Random-Walk Zero-Promotion Test across 3 distinct seeds (`42`, `1337`, `202609`):
     ZERO combinations promoted on EVERY seed.
  8. Planted Synthetic-Edge Discovery Test + Hard `BACKTEST_PASSED` Cap + Leaderboard API & 409 lock.
  9. Real `GOLD#` M15 small-grid factory run on real cached broker bars (`GOLD#__M15.csv.gz`).
"""

from __future__ import annotations

import ast
from decimal import Decimal
import gzip
import json
import os
from pathlib import Path
from typing import Set

from fastapi.testclient import TestClient
import pandas as pd
import pyarrow.parquet as pq
import pytest

from backend.app.core.auth import ensure_api_auth_token
from backend.app.db.models import (
    Combination,
    CombinationLifecycle,
    FactoryBacktestResult,
    FactoryRun,
    SpreadCostProfile,
    SymbolCostSpec,
)
from backend.app.execution.strategy_adapters import get_strategy
from backend.app.strategy_factory import (
    FACTORY_MAX_STATUS,
    FORBIDDEN_FACTORY_STATUSES,
    CombinationSpec,
    FactoryValidationConfig,
    HoldoutAccessViolationError,
    HoldoutAlreadyConsumedError,
    HoldoutVault,
    StrategyFactory,
    apply_fdr_across_trials,
    compute_deflated_sharpe_ratio,
    evaluate_combination_window,
    generate_coarse_grid,
    run_parallel_evaluations,
)
from backend.tests.synthetic_generators import (
    PlantedEdgeTestStrategy,
    generate_planted_edge_ohlcv,
    generate_random_walk_ohlcv,
)


_REPO_ROOT = Path(__file__).resolve().parents[2]
_APP_DIR = _REPO_ROOT / "backend" / "app"
_CACHE_DIR = _APP_DIR / "data" / "ohlcv_cache_utc"


def _extract_imported_modules(py_path: Path) -> Set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    imports: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imports.add(mod)
            for alias in node.names:
                if mod:
                    imports.add(f"{mod}.{alias.name}")
                else:
                    imports.add(alias.name)
    return imports


def _load_real_gold_m15() -> pd.DataFrame:
    path = _CACHE_DIR / "GOLD#__M15.csv.gz"
    assert path.exists(), f"Missing real cached GOLD# M15 file: {path}"
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        df = pd.read_csv(fh)
    df["time"] = pd.to_datetime(df["time"], utc=True)
    return df.sort_values("time").drop_duplicates(subset=["time"]).reset_index(drop=True)


# ---------------------------------------------------------------------------
# 1. AST Isolation Tests (Requirement #5 & Synthetic-Data Guard)
# ---------------------------------------------------------------------------


def test_ast_production_never_imports_synthetic_generators():
    """No production file under backend/app/ may ever import backend.tests or synthetic_generators."""
    violations = []
    for py_file in _APP_DIR.rglob("*.py"):
        mods = _extract_imported_modules(py_file)
        for m in mods:
            if m.startswith("backend.tests") or "synthetic_generators" in m:
                violations.append((str(py_file.relative_to(_REPO_ROOT)), m))
    assert violations == [], f"Production code imported test/synthetic modules: {violations}"


def test_ast_factory_worker_strict_isolation():
    """Requirement #5: factory worker MUST NEVER import mt5_actor, order_executor, MetaTrader5, or live DB session."""
    worker_file = _APP_DIR / "strategy_factory" / "worker.py"
    mods = _extract_imported_modules(worker_file)
    forbidden_substrings = (
        "mt5_actor",
        "order_executor",
        "MetaTrader5",
        "mt5_bridge",
        "db.session",
        "db.models",
        "sqlalchemy",
    )
    bad = [m for m in mods if any(f in m for f in forbidden_substrings)]
    assert bad == [], f"Factory worker violated isolation invariant with imports: {bad}"


# ---------------------------------------------------------------------------
# 2. Physical Holdout Lock & Single-Shot Audit Log (Requirement #1)
# ---------------------------------------------------------------------------


def test_physical_holdout_lock_and_single_shot_enforcement(db_session):
    df = generate_random_walk_ohlcv(n_bars=600, seed=7)
    vault = HoldoutVault.from_dataframe(df, symbol="GOLD#", timeframe="M15", holdout_frac=0.20)
    dev = vault.development

    # Development handle physically holds ZERO bars >= holdout_start_utc and NO holdout attribute
    dev_df, htf_dev = dev.get_dev_df()
    assert pd.Timestamp(dev_df["time"].max()).to_pydatetime() < vault.holdout_start_utc
    for tf_df in htf_dev.values():
        if not tf_df.empty:
            assert pd.Timestamp(tf_df["time"].max()).to_pydatetime() < vault.holdout_start_utc
    assert not hasattr(dev, "unlock_once")
    assert not hasattr(dev, "_HoldoutVault__holdout_eval_df")

    with pytest.raises(HoldoutAccessViolationError):
        dev.assert_not_holdout(vault.holdout_start_utc)

    # Create a run + combination in DB to verify audit logging and persistent single-shot lock
    run = FactoryRun(
        strategy_family="test_holdout_lock",
        symbol="GOLD#",
        timeframe="M15",
        data_version=vault.data_version,
        holdout_access_log_json="[]",
        status="RUNNING",
    )
    db_session.add(run)
    db_session.flush()

    combo_hash = "h" * 64
    db_session.query(FactoryBacktestResult).filter(
        FactoryBacktestResult.combination_id.in_(
            db_session.query(Combination.id).filter(Combination.combo_hash == combo_hash)
        )
    ).delete(synchronize_session=False)
    db_session.query(CombinationLifecycle).filter(
        CombinationLifecycle.combination_id.in_(
            db_session.query(Combination.id).filter(Combination.combo_hash == combo_hash)
        )
    ).delete(synchronize_session=False)
    db_session.query(Combination).filter(Combination.combo_hash == combo_hash).delete(synchronize_session=False)
    db_session.commit()

    combo = Combination(
        combo_hash=combo_hash,
        strategy_id="ema_pullback_v1",
        params_json="{}",
        symbol="GOLD#",
        signal_tf="M15",
        entry_rule_json="{}",
        sl_rule_json="{}",
        tp_rule_json="{}",
        exit_profile_json="{}",
    )
    db_session.add(combo)
    db_session.flush()

    # First unlock succeeds and logs into factory_runs.holdout_access_log_json
    h_slice = vault.unlock_once(
        combo_hash=combo_hash,
        combination_id=combo.id,
        run_id=run.id,
        db=db_session,
        caller="test_holdout_once",
    )
    assert h_slice.holdout_bars_count == 120
    log = json.loads(run.holdout_access_log_json or "[]")
    assert len(log) == 1
    assert log[0]["combo_hash"] == combo_hash
    assert log[0]["caller"] == "test_holdout_once"

    # Persist HOLDOUT result row as factory does
    db_session.add(
        FactoryBacktestResult(
            combination_id=combo.id,
            run_id=run.id,
            window_type="HOLDOUT",
            trades=35,
            passed=False,
        )
    )
    db_session.commit()

    # Second unlock on same vault fails
    with pytest.raises(HoldoutAlreadyConsumedError):
        vault.unlock_once(combo_hash=combo_hash, combination_id=combo.id, run_id=run.id, db=db_session)

    # Second unlock on a BRAND-NEW vault instance against the same DB ALSO fails (ever!)
    vault2 = HoldoutVault.from_dataframe(df, symbol="GOLD#", timeframe="M15", holdout_frac=0.20)
    with pytest.raises(HoldoutAlreadyConsumedError):
        vault2.unlock_once(combo_hash=combo_hash, combination_id=combo.id, run_id=run.id, db=db_session)


# ---------------------------------------------------------------------------
# 3. Cumulative Trial Counting & Multiple-Testing Penalty (Requirement #2)
# ---------------------------------------------------------------------------


def test_total_trial_counting_penalizes_dsr_and_fdr(db_session, tmp_path):
    """Deflated Sharpe & BH FDR must use TOTAL trials (grid + Optuna + reruns)."""
    import numpy as np

    r_sample = np.array([0.35, -1.0, 0.9, 1.2, -0.5, 0.8, 0.6, -1.0, 1.1, 0.5] * 6, dtype=float)
    dsr_1 = compute_deflated_sharpe_ratio(r_sample, n_trials=1)
    dsr_50 = compute_deflated_sharpe_ratio(r_sample, n_trials=50)
    dsr_500 = compute_deflated_sharpe_ratio(r_sample, n_trials=500)
    assert dsr_1 >= dsr_50 >= dsr_500
    assert dsr_500 < dsr_1

    q_1 = apply_fdr_across_trials([0.02], total_trials_tested=1)[0]
    q_50 = apply_fdr_across_trials([0.02], total_trials_tested=50)[0]
    assert q_50 > q_1

    # Verify cumulative trial counting across 2 consecutive FactoryRuns on same family
    df = generate_random_walk_ohlcv(n_bars=800, seed=19)
    vault = HoldoutVault.from_dataframe(df, symbol="GOLD#", timeframe="M15")
    strat = get_strategy("session_breakout_v1")
    grid = generate_coarse_grid(
        strategy_id=strat.id,
        params_schema=strat.params_schema,
        symbol="GOLD#",
        signal_tf="M15",
        htf_filters=["NONE"],
        exit_profiles=[{"trail_mode": "HWM_TIERS", "partial_pct_at_tp1": 70}],
        max_candidates=2,
    )
    fam = "trial_count_test_family"
    cfg = FactoryValidationConfig(optuna_trials_per_top=3, optuna_top_k=1, max_workers=1, mc_resamples=100)
    factory = StrategyFactory(config=cfg, equity_dir=tmp_path)

    r1 = factory.run(db_session, vault=vault, candidates=grid, strategy_family=fam, use_optuna_refinement=True)
    # 2 grid + 3 Optuna = 5 trials in run 1
    assert r1["n_trials_this_run"] == 5
    assert r1["total_trials_cumulative"] >= 5

    r2 = factory.run(db_session, vault=vault, candidates=grid, strategy_family=fam, use_optuna_refinement=True)
    assert r2["n_trials_this_run"] == 5
    assert r2["total_trials_cumulative"] == r1["total_trials_cumulative"] + 5


# ---------------------------------------------------------------------------
# 4. Minimum Evidence Gate: <100 IS or <30 Holdout Rejected (Requirement #3)
# ---------------------------------------------------------------------------


def test_minimum_evidence_gate_rejects_under_100_is_or_under_30_holdout(db_session, tmp_path):
    """Regardless of score, <100 IS trades or <30 holdout trades MUST be rejected."""
    # Short planted-edge dataset: strong win rate, but < 100 IS trades
    df_short = generate_planted_edge_ohlcv(n_bars=900, seed=303, event_interval=30)
    vault_short = HoldoutVault.from_dataframe(df_short, symbol="GOLD#", timeframe="M15")
    planted = PlantedEdgeTestStrategy()
    combo = CombinationSpec(
        strategy_id=planted.id,
        strategy_params={"wick_atr_min": 1.2, "vol_mult_min": 1.8, "entry_type": "MARKET"},
        symbol="GOLD#",
        signal_tf="M15",
    )
    factory_is = StrategyFactory(
        config=FactoryValidationConfig(
            min_is_trades=100,
            min_holdout_trades=30,
            optuna_trials_per_top=0,
            mc_resamples=100,
        ),
        equity_dir=tmp_path,
        custom_strategies={planted.id: planted},
    )
    res_is = factory_is.run(
        db_session,
        vault=vault_short,
        candidates=[combo],
        strategy_family="min_evidence_is_test",
        use_optuna_refinement=False,
    )
    assert res_is["passed_count"] == 0
    assert res_is["gate_rejections"]["INSUFFICIENT_IS_TRADES"] == 1
    # Holdout was NEVER even unlocked because IS gate failed
    assert len(res_is["holdout_access_log"]) == 0

    # Now test >= 100 IS trades + strong OOS, but < 30 holdout trades -> MUST fail at holdout gate
    df_med = generate_planted_edge_ohlcv(n_bars=4400, seed=304, event_interval=13)
    vault_med = HoldoutVault.from_dataframe(df_med, symbol="GOLD#", timeframe="M15", holdout_frac=0.10)
    combo_ho = CombinationSpec(
        strategy_id=planted.id,
        strategy_params={"wick_atr_min": 1.2, "vol_mult_min": 1.8, "entry_type": "MARKET"},
        symbol="GOLD#",
        signal_tf="M15",
        htf_filter="NONE",
        session_window="ALL",
        sl_rule={"sl_mode": "ATR_MULT", "atr_tf": "M15", "atr_mult": 1.5, "sl_buffer_atr": 0.2},
        tp_rule={"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 50},
        exit_profile={"trail_mode": "HWM_TIERS", "partial_pct_at_tp1": 50},
    )
    factory_ho = StrategyFactory(
        config=FactoryValidationConfig(
            min_is_trades=100,
            min_oos_trades_scalp=20,
            min_holdout_trades=30,
            min_deflated_sharpe=0.50,
            fdr_alpha=0.20,
            require_min_months=1,
            max_single_month_share=1.0,
            optuna_trials_per_top=0,
            mc_resamples=200,
        ),
        equity_dir=tmp_path,
        custom_strategies={planted.id: planted},
    )
    res_ho = factory_ho.run(
        db_session,
        vault=vault_med,
        candidates=[combo_ho],
        strategy_family="min_evidence_ho_test",
        use_optuna_refinement=False,
    )
    assert res_ho["passed_count"] == 0
    assert res_ho["gate_rejections"]["INSUFFICIENT_HOLDOUT_TRADES"] == 1
    assert len(res_ho["holdout_access_log"]) == 1


# ---------------------------------------------------------------------------
# 5. Real Phase 2 Costs & Stress Multipliers + Multiprocessing Pool (Req #4, #5)
# ---------------------------------------------------------------------------


def test_real_phase2_tod_costs_stress_and_multiprocessing_pool(db_session):
    """Verify ToD spread, commission, swap, 1.5x/2x stress costs, and spawned multiprocessing worker PIDs."""
    # Seed Phase 2 ToD spreads & SymbolCostSpec
    for h in range(24):
        db_session.add(
            SpreadCostProfile(
                symbol="GOLD#",
                hour_utc=h,
                session_tag="ASIAN" if h < 7 else "LONDON",
                sample_count=50,
                mean_spread_points=Decimal("42.00" if h < 7 else "18.00"),
                median_spread_points=Decimal("40.00" if h < 7 else "16.00"),
                p95_spread_points=Decimal("55.00"),
                max_spread_points=Decimal("65.00"),
                source="LIVE_TICK",
            )
        )
    db_session.add(
        SymbolCostSpec(
            symbol="GOLD#",
            commission_per_lot_usd=Decimal("7.0000"),
            swap_long=Decimal("-12.5000"),
            swap_short=Decimal("-4.0000"),
            three_day_swap_day=2,
            contract_size=Decimal("100.0000"),
            tick_size=Decimal("0.010000"),
            tick_value=Decimal("1.000000"),
            digits=2,
        )
    )
    db_session.commit()

    df = generate_planted_edge_ohlcv(n_bars=700, seed=55, event_interval=24)
    planted = PlantedEdgeTestStrategy()
    combo_dict = CombinationSpec(
        strategy_id=planted.id,
        strategy_params={"wick_atr_min": 1.2, "vol_mult_min": 1.8, "entry_type": "MARKET"},
        symbol="GOLD#",
        signal_tf="M15",
    ).to_canonical_dict()

    cost_snap = {
        "tod_spread_by_hour": {h: (40.0 if h < 7 else 16.0) for h in range(24)},
        "commission_per_lot_usd": 7.0,
        "swap_long": -12.5,
        "swap_short": -4.0,
        "three_day_swap_day": 2,
    }
    res_base = evaluate_combination_window(
        combo_dict=combo_dict,
        df=df,
        cost_snapshot=cost_snap,
        spread_mult=1.0,
        slippage_mult=1.0,
        custom_strategy=planted,
    )
    res_stress = evaluate_combination_window(
        combo_dict=combo_dict,
        df=df,
        cost_snapshot=cost_snap,
        spread_mult=1.5,
        slippage_mult=2.0,
        custom_strategy=planted,
    )
    assert len(res_base["trades"]) > 5
    assert len(res_stress["trades"]) > 5
    # Verify real commission & elevated per-trade/per-lot stress costs (1.5x spread, 2x slippage)
    assert sum(t["commission"] for t in res_base["trades"]) > 0.0
    base_cost_per_lot = sum(
        (t["spread_cost"] + t["commission"] + t["slippage_cost"]) / max(1e-6, t["lots"])
        for t in res_base["trades"]
    ) / len(res_base["trades"])
    stress_cost_per_lot = sum(
        (t["spread_cost"] + t["commission"] + t["slippage_cost"]) / max(1e-6, t["lots"])
        for t in res_stress["trades"]
    ) / len(res_stress["trades"])
    assert stress_cost_per_lot > base_cost_per_lot

    # Verify isolated `spawn` multiprocessing worker pool executes in real child PIDs
    strat_builtin = get_strategy("session_breakout_v1")
    grid_2 = generate_coarse_grid(
        strategy_id=strat_builtin.id,
        params_schema=strat_builtin.params_schema,
        symbol="GOLD#",
        signal_tf="M15",
        htf_filters=["NONE"],
        exit_profiles=[{"trail_mode": "HWM_TIERS", "partial_pct_at_tp1": 70}],
        max_candidates=2,
    )
    tasks = [
        {"job_id": idx + 1, "combo_hash": c.combo_hash, "combo_dict": c.to_canonical_dict(), "df": df, "cost_snapshot": cost_snap}
        for idx, c in enumerate(grid_2)
    ]
    pool_out = run_parallel_evaluations(tasks, max_workers=2)
    assert len(pool_out) == 2
    assert all(o["worker_pid"] != os.getpid() for o in pool_out)


# ---------------------------------------------------------------------------
# 6. Pure Random-Walk Zero-Promotion Test across 3 Seeds (Requirement #6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [42, 1337, 202609])
def test_random_walk_promotes_zero_combinations_across_three_seeds(db_session, tmp_path, seed: int):
    """False-discovery check: across 3 distinct seeds of pure random-walk data,
    the Strategy Factory MUST promote ZERO combinations."""
    df_rw = generate_random_walk_ohlcv(n_bars=3200, seed=seed, bar_vol=2.4, spread_points=20)
    vault = HoldoutVault.from_dataframe(df_rw, symbol="GOLD#", timeframe="M15", holdout_frac=0.20)

    candidates = []
    for sid in ("liquidity_sweep_fvg_v1", "session_breakout_v1"):
        strat = get_strategy(sid)
        candidates.extend(
            generate_coarse_grid(
                strategy_id=sid,
                params_schema=strat.params_schema,
                symbol="GOLD#",
                signal_tf="M15",
                htf_filters=["NONE"],
                exit_profiles=[{"trail_mode": "HWM_TIERS", "partial_pct_at_tp1": 70}],
                max_candidates=4,
            )
        )

    factory = StrategyFactory(
        config=FactoryValidationConfig(
            min_is_trades=100,
            min_oos_trades_scalp=100,
            min_holdout_trades=30,
            optuna_trials_per_top=3,
            optuna_top_k=1,
            mc_resamples=300,
            seed=seed,
        ),
        equity_dir=tmp_path,
    )
    res = factory.run(
        db_session,
        vault=vault,
        candidates=candidates,
        strategy_family=f"rw_null_seed_{seed}",
        use_optuna_refinement=True,
    )
    assert res["passed_count"] == 0, f"False discovery on pure random-walk seed={seed}: {res['passed_combinations']}"
    # Also verify no lifecycle row ever exceeds BACKTEST_PASSED
    for ev in res["evaluated"]:
        assert ev["status"] not in FORBIDDEN_FACTORY_STATUSES


# ---------------------------------------------------------------------------
# 7. Planted Synthetic-Edge Discovery + BACKTEST_PASSED Cap + API (Req #6, #7)
# ---------------------------------------------------------------------------


def test_planted_edge_discovered_capped_at_backtest_passed_and_leaderboard_api(db_session, tmp_path):
    """Factory MUST discover the planted edge through ALL Section 5.3 gates, cap its
    status at BACKTEST_PASSED, save Parquet curves, and expose it via Leaderboard API."""
    df_edge = generate_planted_edge_ohlcv(n_bars=10500, seed=777, event_interval=13, spread_points=16)
    vault = HoldoutVault.from_dataframe(df_edge, symbol="GOLD#", timeframe="M15", holdout_frac=0.20)
    planted = PlantedEdgeTestStrategy()

    grid = generate_coarse_grid(
        strategy_id=planted.id,
        params_schema=planted.params_schema,
        symbol="GOLD#",
        signal_tf="M15",
        htf_filters=["NONE"],
        session_windows=["ALL"],
        sl_rules=[{"sl_mode": "ATR_MULT", "atr_tf": "M15", "atr_mult": 1.5, "sl_buffer_atr": 0.20}],
        tp_rules=[{"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 50}],
        exit_profiles=[{"trail_mode": "HWM_TIERS", "partial_pct_at_tp1": 50}],
        param_overrides_grid={"wick_atr_min": [0.9, 1.2], "vol_mult_min": [1.5, 1.8], "entry_type": ["MARKET"]},
        max_candidates=4,
    )

    factory = StrategyFactory(
        config=FactoryValidationConfig(
            min_is_trades=100,
            min_oos_trades_scalp=100,
            min_holdout_trades=30,
            min_deflated_sharpe=0.95,
            fdr_alpha=0.10,
            max_mc_dd95_r=16.0,
            max_single_month_share=0.30,
            require_min_months=4,
            holdout_min_pf=1.10,
            optuna_trials_per_top=2,
            optuna_top_k=1,
            mc_resamples=1000,
            seed=777,
        ),
        equity_dir=tmp_path,
        custom_strategies={planted.id: planted},
    )
    res = factory.run(
        db_session,
        vault=vault,
        candidates=grid,
        strategy_family="planted_edge_acceptance",
        use_optuna_refinement=True,
    )

    assert res["passed_count"] >= 1, f"Factory failed to discover planted edge: {res['gate_rejections']} / {res['evaluated']}"
    top = res["passed_combinations"][0]
    assert top["status"] == FACTORY_MAX_STATUS == "BACKTEST_PASSED"
    assert top["is_metrics"]["trades"] >= 100
    assert top["holdout_metrics"]["trades"] >= 30
    assert top["holdout_metrics"]["expectancy_r"] > 0.0
    assert top["holdout_metrics"]["profit_factor"] > 1.10
    assert top["stress_metrics"]["expectancy_r"] > 0.0
    assert len(res["holdout_access_log"]) >= 1

    # Verify Parquet equity curve written and readable
    wf_row = (
        db_session.query(FactoryBacktestResult)
        .filter(
            FactoryBacktestResult.combination_id == top["combination_id"],
            FactoryBacktestResult.window_type == "WF_OOS",
        )
        .first()
    )
    assert wf_row is not None and wf_row.equity_curve_ref
    eq_path = Path(wf_row.equity_curve_ref)
    assert eq_path.exists()
    eq_df = pq.read_table(eq_path).to_pandas()
    assert not eq_df.empty

    # Verify API endpoints + Phase 4 409 promotion lock
    from backend.app.api.server import create_app

    app = create_app(enable_lifespan_tasks=False)
    token = ensure_api_auth_token()
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        r_lb = client.get("/api/factory/leaderboard?symbol=GOLD%23&status=BACKTEST_PASSED", headers=headers)
        assert r_lb.status_code == 200
        lb_data = r_lb.json()
        assert lb_data["total"] >= 1
        assert lb_data["items"][0]["status"] == "BACKTEST_PASSED"

        cid = top["combination_id"]
        r_det = client.get(f"/api/factory/combinations/{cid}", headers=headers)
        assert r_det.status_code == 200
        assert len(r_det.json()["oos_equity_curve"]) > 0

        r_runs = client.get("/api/factory/runs", headers=headers)
        assert r_runs.status_code == 200
        assert len(r_runs.json()["runs"]) >= 1

        # Promotion past BACKTEST_PASSED MUST be blocked (409 Conflict) in Phase 4!
        r_prom = client.post(
            f"/api/factory/combinations/{cid}/promote",
            json={"target_status": "SHADOW"},
            headers=headers,
        )
        assert r_prom.status_code == 409

        # Retire works cleanly
        r_ret = client.post(
            f"/api/factory/combinations/{cid}/retire",
            json={"reason": "Acceptance test retire check"},
            headers=headers,
        )
        assert r_ret.status_code == 200
        assert r_ret.json()["status"] == "RETIRED"


# ---------------------------------------------------------------------------
# 8. Real GOLD# M15 Small-Grid Factory Run (Real Broker Bars)
# ---------------------------------------------------------------------------


def test_real_gold_m15_small_grid_factory_run(db_session, tmp_path):
    """Run the full Strategy Factory on real cached GOLD# M15 broker bars."""
    df_gold = _load_real_gold_m15().tail(4500).reset_index(drop=True)
    vault = HoldoutVault.from_dataframe(df_gold, symbol="GOLD#", timeframe="M15", holdout_frac=0.20)

    candidates = []
    for sid in ("liquidity_sweep_fvg_v1", "session_breakout_v1"):
        strat = get_strategy(sid)
        candidates.extend(
            generate_coarse_grid(
                strategy_id=sid,
                params_schema=strat.params_schema,
                symbol="GOLD#",
                signal_tf="M15",
                htf_filters=["NONE", "H1"],
                exit_profiles=[
                    {"trail_mode": "HWM_TIERS", "partial_pct_at_tp1": 70},
                    {"trail_mode": "ATR_CHANDELIER", "partial_pct_at_tp1": 50, "chandelier_atr_mult": 2.0},
                ],
                max_candidates=4,
            )
        )

    factory = StrategyFactory(
        config=FactoryValidationConfig(
            min_is_trades=100,
            min_oos_trades_scalp=100,
            min_holdout_trades=30,
            optuna_trials_per_top=2,
            optuna_top_k=1,
            max_workers=4,
            mc_resamples=500,
            seed=42,
        ),
        equity_dir=tmp_path,
    )
    res = factory.run(
        db_session,
        vault=vault,
        candidates=candidates,
        strategy_family="gold_m15_real_small_grid",
        use_optuna_refinement=True,
    )
    assert res["n_trials_this_run"] >= len(candidates)
    assert res["unique_combinations_evaluated"] >= len(candidates)
    # Every evaluated combo must respect the Phase 4 BACKTEST_PASSED maximum status
    for ev in res["evaluated"]:
        assert ev["status"] in ("BACKTEST_PASSED", "REJECTED", "INSUFFICIENT_DATA")
