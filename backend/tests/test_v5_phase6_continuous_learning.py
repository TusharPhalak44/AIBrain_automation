"""AIBrain V5 Phase 6 — Continuous Learning Loop & Pre-Phase 6 Hardening Tests.

Covers:
  Pre-Phase 6 Item 1:
    - live_edge_gate override max 24h cap, approved_by + reason required, SystemHealthEvent +
      Telegram alert on set AND automatic expiry + Telegram alert blocking LIVE AUTO again.
  Pre-Phase 6 Item 2:
    - PROBATION demotion takes immediate effect on the very next signal (no cached risk %).
    - RETIRED combination can NEVER dispatch an order.
  Phase 6 Rules:
    - Reduce-only adaptive risk (never raises above approved stage cap; pauses when CI upper < 0).
    - Three-pronged drift detection (OOS CI drop, Page-Hinkley R shift, feature PSI > 0.25) +
      nightly `live_performance` rollup + auto-demotion.
    - Weekly deep run NEVER hot-swaps live combination params — creates a BRAND-NEW combination
      at BACKTEST_PASSED validated through Module C StrategyFactory with physical HoldoutVault
      lock and cumulative (never reset) trial count.
    - Max-2-changes/week guardrail, reduce/filter-only & 60% over-filtering rule rails.
    - 1-click versioned rollback restoring the exact previous state (LearnedPairRule & Combination).
    - Plain-language weekly Telegram report & Phase 6 API routes.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest

from backend.app.ai_brain.learning.continuous_learning import (
    compute_combination_adaptive_multiplier,
    compute_psi,
    generate_weekly_learning_report,
    page_hinkley_drift,
    rollback_learning_version,
    run_weekly_learning_cycle,
    update_live_performance_and_drift,
    validate_rule_reduce_or_filter_only,
)
from backend.app.ai_brain.learning.scorecard_engine import (
    LIVE_EDGE_OVERRIDE_PHRASE,
    check_live_edge_gate,
    record_live_edge_gate_override,
)
from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import (
    AppSettings,
    Combination,
    CombinationLifecycle,
    FactoryBacktestResult,
    FactoryRun,
    LearnedPairRule,
    LearningVersionSnapshot,
    LivePerformance,
    SystemHealthEvent,
    TradeFeature,
    TradeLedger,
)
from backend.app.mt5_bridge.order_executor import ExecutionResult
from backend.app.strategy_factory import (
    FACTORY_MAX_STATUS,
    FactoryValidationConfig,
    HoldoutVault,
    PromotionManager,
    get_combination_status,
)
from backend.tests.synthetic_generators import PlantedEdgeTestStrategy, generate_planted_edge_ohlcv


# ---------------------------------------------------------------------------
# Pre-Phase 6 Item 1: Hardened live_edge_gate Override (24h cap, audit, expiry)
# ---------------------------------------------------------------------------


def test_live_edge_gate_override_max_24h_audit_telegram_and_auto_expiry(db_session):
    db_session.query(CombinationLifecycle).delete(synchronize_session=False)
    db_session.query(TradeFeature).delete(synchronize_session=False)
    db_session.query(SystemHealthEvent).filter(SystemHealthEvent.component == "LIVE_EDGE_GATE").delete(
        synchronize_session=False
    )
    st = db_session.query(AppSettings).filter_by(id=1).first()
    st.live_edge_gate_enabled = True
    st.live_edge_gate_override_until_utc = None
    db_session.commit()

    t0 = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)

    # Empty reason or automated/empty approved_by MUST be rejected
    ok_no_reason, _, _ = record_live_edge_gate_override(
        db_session, confirmation_text=LIVE_EDGE_OVERRIDE_PHRASE, reason="   ", approved_by="Tushar", now_dt=t0
    )
    assert ok_no_reason is False

    ok_auto, _, _ = record_live_edge_gate_override(
        db_session, confirmation_text=LIVE_EDGE_OVERRIDE_PHRASE, reason="test", approved_by="auto", now_dt=t0
    )
    assert ok_auto is False

    # Requesting 72h is strictly clamped to 24h max, logs SystemHealthEvent, and sends Telegram alert
    with patch("backend.app.ai_brain.telegram_notifier.telegram_notifier.dispatch_fire_and_forget") as mock_tg:
        ok, _, until = record_live_edge_gate_override(
            db_session,
            confirmation_text=LIVE_EDGE_OVERRIDE_PHRASE,
            reason="Controlled live smoke test",
            approved_by="Tushar",
            duration_hours=72,
            now_dt=t0,
            require_explicit_approver=True,
        )
        assert ok is True
        assert until == t0 + timedelta(hours=24)  # Clamped to max 24h!
        assert mock_tg.call_count == 1
        assert "OVERRIDE SET" in mock_tg.call_args.kwargs["html_message"]

    set_evt = (
        db_session.query(SystemHealthEvent)
        .filter(SystemHealthEvent.title == "LIVE_EDGE_GATE_OVERRIDE_SET")
        .order_by(SystemHealthEvent.id.desc())
        .first()
    )
    assert set_evt is not None
    det = json.loads(set_evt.details_json or "{}")
    assert det["approved_by"] == "Tushar"
    assert det["applied_hours"] == 24

    # While active (t0 + 12h), LIVE AUTO is allowed
    chk_active = check_live_edge_gate(db_session, account_type="LIVE", execution_mode="AUTO", now_dt=t0 + timedelta(hours=12))
    assert chk_active["allowed"] is True
    assert chk_active["override_active"] is True

    # After expiry (t0 + 24h + 1m), override auto-expires, logs SystemHealthEvent, alerts Telegram, and BLOCKS LIVE AUTO again!
    with patch("backend.app.ai_brain.telegram_notifier.telegram_notifier.dispatch_fire_and_forget") as mock_tg_exp:
        chk_expired = check_live_edge_gate(
            db_session,
            account_type="LIVE",
            execution_mode="AUTO",
            now_dt=t0 + timedelta(hours=24, minutes=1),
        )
        assert chk_expired["allowed"] is False
        assert chk_expired["override_active"] is False
        assert chk_expired["override_expired"] is True
        assert chk_expired["status_code"] == "LIVE_EDGE_GATE_BLOCKED"
        assert mock_tg_exp.call_count == 1
        assert "EXPIRED" in mock_tg_exp.call_args.kwargs["html_message"]

    db_session.refresh(st)
    assert st.live_edge_gate_override_until_utc is None
    exp_evt = (
        db_session.query(SystemHealthEvent)
        .filter(SystemHealthEvent.title == "LIVE_EDGE_GATE_OVERRIDE_EXPIRED")
        .order_by(SystemHealthEvent.id.desc())
        .first()
    )
    assert exp_evt is not None


# ---------------------------------------------------------------------------
# Pre-Phase 6 Item 2: PROBATION Immediate Effect & RETIRED Zero Dispatch
# ---------------------------------------------------------------------------


def test_probation_takes_effect_on_next_signal_and_retired_never_dispatches(db_session):
    pm = PromotionManager()
    t0 = datetime(2026, 4, 7, 14, 0, tzinfo=timezone.utc)  # Tuesday 14:00 UTC (London-NY overlap)

    # Seed an active DEMO combination (using DEMO so RiskGovernor & GateChain allow dispatch cleanly)
    combo = Combination(
        combo_hash=uuid.uuid4().hex + uuid.uuid4().hex,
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
    db_session.add(CombinationLifecycle(combination_id=combo.id, status="DEMO", status_since_utc=t0 - timedelta(days=5)))
    st = db_session.query(AppSettings).filter_by(id=1).first()
    st.active_account_type = "DEMO"
    st.execution_mode = "AUTO"
    db_session.commit()

    fake_gate_ok = MagicMock(allowed=True, computed_lots=0.05, status_code="OK", primary_reason=None)
    fake_gate_ok.to_summary_dict.return_value = {"allowed": True, "computed_lots": 0.05}
    fake_exec_ok = ExecutionResult(ok=True, status="EXECUTED", ticket=12345, lots=0.05)

    # 1. Before demotion (DEMO): risk_multiplier == 1.0
    with (
        patch("backend.app.ai_brain.gate_chain.gate_chain.evaluate", return_value=fake_gate_ok) as mock_gate,
        patch("backend.app.mt5_bridge.order_executor.order_executor.execute_auto_order", new_callable=AsyncMock, return_value=fake_exec_ok) as mock_exec,
    ):
        r1 = asyncio.run(
            pm.dispatch_combination_signal(
                db_session,
                combination_id=combo.id,
                symbol="GOLD#",
                direction="BUY",
                entry_price=2650.0,
                sl=2645.0,
                tp1=2658.0,
                tp2=2665.0,
                now_dt=t0,
            )
        )
        assert r1["dispatched"] is True
        assert mock_gate.call_args.kwargs["risk_multiplier"] == pytest.approx(1.0)
        assert mock_exec.call_args.kwargs["risk_multiplier"] == pytest.approx(1.0)

    # 2. Demote to PROBATION -> VERY NEXT signal immediately uses <= 0.25x risk (NO cached risk %!)
    db_session.add(CombinationLifecycle(combination_id=combo.id, status="PROBATION", status_since_utc=t0 + timedelta(seconds=1)))
    db_session.commit()

    with (
        patch("backend.app.ai_brain.gate_chain.gate_chain.evaluate", return_value=fake_gate_ok) as mock_gate,
        patch("backend.app.mt5_bridge.order_executor.order_executor.execute_auto_order", new_callable=AsyncMock, return_value=fake_exec_ok) as mock_exec,
    ):
        r2 = asyncio.run(
            pm.dispatch_combination_signal(
                db_session,
                combination_id=combo.id,
                symbol="GOLD#",
                direction="BUY",
                entry_price=2650.0,
                sl=2645.0,
                tp1=2658.0,
                tp2=2665.0,
                now_dt=t0 + timedelta(seconds=2),
            )
        )
        assert r2["dispatched"] is True
        assert mock_gate.call_args.kwargs["risk_multiplier"] <= 0.25
        assert mock_exec.call_args.kwargs["risk_multiplier"] <= 0.25

    # 3. Demote to RETIRED -> can NEVER dispatch an order!
    db_session.add(CombinationLifecycle(combination_id=combo.id, status="RETIRED", status_since_utc=t0 + timedelta(seconds=3)))
    db_session.commit()

    with patch("backend.app.mt5_bridge.order_executor.order_executor.execute_auto_order", new_callable=AsyncMock) as mock_exec_ret:
        r3 = asyncio.run(
            pm.dispatch_combination_signal(
                db_session,
                combination_id=combo.id,
                symbol="GOLD#",
                direction="BUY",
                entry_price=2650.0,
                sl=2645.0,
                tp1=2658.0,
                tp2=2665.0,
                now_dt=t0 + timedelta(seconds=4),
            )
        )
        assert r3["dispatched"] is False
        assert r3["status"] == "BLOCKED_LIFECYCLE_STAGE"
        mock_exec_ret.assert_not_called()


# ---------------------------------------------------------------------------
# Phase 6 Rule 1 + Drift Detection + Live Performance Rollup
# ---------------------------------------------------------------------------


def test_reduce_only_adaptive_risk_drift_detectors_and_live_performance_rollup(db_session):
    # 1. Adaptive risk NEVER raises above approved stage cap
    m_over, _ = compute_combination_adaptive_multiplier(
        live_ci_low=2.5, live_ci_high=4.0, oos_expectancy=0.5, trades_count=40, stage_status="LIVE"
    )
    assert m_over == 1.0  # Clamped strictly to <= 1.0

    m_prob, _ = compute_combination_adaptive_multiplier(
        live_ci_low=2.5, live_ci_high=4.0, oos_expectancy=0.5, trades_count=40, stage_status="PROBATION"
    )
    assert m_prob <= 0.25  # Never exceeds PROBATION stage cap!

    m_half, _ = compute_combination_adaptive_multiplier(
        live_ci_low=0.25, live_ci_high=0.60, oos_expectancy=0.50, trades_count=40, stage_status="LIVE"
    )
    assert m_half == pytest.approx(0.50, abs=1e-4)

    m_pause, st_pause = compute_combination_adaptive_multiplier(
        live_ci_low=-0.40, live_ci_high=-0.05, oos_expectancy=0.50, trades_count=40, stage_status="LIVE"
    )
    assert m_pause == 0.0
    assert "PAUSED" in st_pause

    # 2. Rule guardrails: reject stop widening, size increase, and > 60% over-filtering
    ok_widen, _ = validate_rule_reduce_or_filter_only({"field": "spread_pct_of_sl", "op": ">", "value": 12}, {"decision": "BLOCK", "widen_sl": 1.5})
    assert ok_widen is False
    ok_raise, _ = validate_rule_reduce_or_filter_only({}, {"decision": "REDUCE_RISK", "risk_multiplier": 1.5})
    assert ok_raise is False
    ok_overfilt, _ = validate_rule_reduce_or_filter_only({"field": "session", "op": "==", "value": "LONDON"}, {"decision": "BLOCK"}, historical_block_rate=0.72)
    assert ok_overfilt is False
    ok_good, _ = validate_rule_reduce_or_filter_only({"field": "spread_pct_of_sl", "op": ">", "value": 12}, {"decision": "BLOCK"}, historical_block_rate=0.20)
    assert ok_good is True

    # 3. Page-Hinkley & PSI drift detectors
    drifted_bad, ph_bad = page_hinkley_drift([-0.5] * 20, expected_mean=0.40)
    drifted_good, _ = page_hinkley_drift([0.45, 0.35, 0.50, 0.40] * 5, expected_mean=0.40)
    assert drifted_bad is True and ph_bad > 4.0
    assert drifted_good is False

    psi_shifted = compute_psi([10.0 + (i % 5) for i in range(40)], [80.0 + (i % 5) for i in range(40)])
    psi_stable = compute_psi([10.0 + (i % 5) for i in range(40)], [10.0 + (i % 5) for i in range(40)])
    assert psi_shifted > 0.25
    assert psi_stable < 0.05

    # 4. Nightly live_performance rollup & automatic PROBATION demotion on drift
    t0 = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
    run = FactoryRun(strategy_family="drift_test", symbol="GOLD#", timeframe="M15", data_version="v1", n_trials=5, total_trials_cumulative=5, status="COMPLETED")
    db_session.add(run)
    db_session.flush()
    combo = Combination(
        combo_hash=uuid.uuid4().hex + uuid.uuid4().hex,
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
    db_session.add(
        FactoryBacktestResult(
            combination_id=combo.id,
            run_id=run.id,
            window_type="WF_OOS",
            trades=120,
            expectancy_r=Decimal("0.4500"),
            expectancy_ci_low=Decimal("0.2000"),
            expectancy_ci_high=Decimal("0.7000"),
            mc_dd95_r=Decimal("6.0000"),
            passed=True,
        )
    )
    db_session.add(CombinationLifecycle(combination_id=combo.id, status="DEMO", status_since_utc=t0 - timedelta(days=20)))
    for idx in range(15):
        db_session.add(
            TradeLedger(
                account_type="DEMO",
                position_id=950000 + idx,
                symbol="GOLD#",
                direction="BUY",
                mode="SCALP",
                status="CLOSED",
                lots=Decimal("0.05"),
                initial_lots=Decimal("0.05"),
                entry_price=Decimal("2650.0"),
                sl=Decimal("2645.0"),
                initial_sl=Decimal("2645.0"),
                tp1=Decimal("2657.5"),
                tp2=Decimal("2662.5"),
                net_pnl=Decimal("-15.00"),
                r_multiple=Decimal("-0.35"),
                combination_id=combo.id,
                opened_at_utc=t0 - timedelta(days=10) + timedelta(hours=idx * 4),
                closed_at_utc=t0 - timedelta(days=10) + timedelta(hours=idx * 4 + 1),
            )
        )
    db_session.commit()

    rollup = update_live_performance_and_drift(db_session, now_dt=t0)
    assert rollup["drift_count"] >= 1
    assert get_combination_status(db_session, combo.id) == "PROBATION"
    lp_row = db_session.query(LivePerformance).filter_by(combination_id=combo.id, perf_date="2026-04-01").first()
    assert lp_row is not None and lp_row.drift_flag is True


# ---------------------------------------------------------------------------
# Phase 6 Rules 2 & 3: Weekly Run -> NEW Combo at BACKTEST_PASSED + Cumulative Trials
# ---------------------------------------------------------------------------


def test_weekly_learning_creates_new_combo_never_hotswaps_and_accumulates_trials(db_session, tmp_path):
    """New params from weekly learning NEVER hot-swap the live combination; they create a
    BRAND-NEW Combination at BACKTEST_PASSED validated with HoldoutVault & cumulative trials."""
    df_edge = generate_planted_edge_ohlcv(n_bars=10500, seed=888, event_interval=13, spread_points=16)
    vault = HoldoutVault.from_dataframe(df_edge, symbol="GOLD#", timeframe="M15", holdout_frac=0.20)
    planted = PlantedEdgeTestStrategy()

    # Seed prior FactoryRun with 20 trials so we prove weekly run accumulates trials (never resets!)
    prior_run = FactoryRun(
        strategy_family=planted.id,
        symbol="GOLD#",
        timeframe="M15",
        data_version="prior-v1",
        n_trials=20,
        total_trials_cumulative=20,
        status="COMPLETED",
    )
    db_session.add(prior_run)
    db_session.flush()

    base_params = {"wick_atr_min": 2.1, "vol_mult_min": 2.4, "entry_type": "MARKET"}
    base_combo = Combination(
        combo_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        strategy_id=planted.id,
        params_json=json.dumps(base_params, sort_keys=True),
        symbol="GOLD#",
        signal_tf="M15",
        trigger_tf="M15",
        htf_filter="NONE",
        session_window="ALL",
        days_json=json.dumps([0, 1, 2, 3, 4]),
        news_filter_json=json.dumps({"enabled": True, "minutes": 15}),
        entry_rule_json=json.dumps({"entry_type": "MARKET", "trigger_tf": "M15", "max_entry_drift_atr": 0.15, "limit_ttl_bars": 12}),
        sl_rule_json=json.dumps({"sl_mode": "ATR_MULT", "atr_tf": "M15", "atr_mult": 1.6, "sl_buffer_atr": 0.25}),
        tp_rule_json=json.dumps({"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 50}),
        exit_profile_json=json.dumps({"trail_mode": "HWM_TIERS", "partial_pct_at_tp1": 50}),
        regime_filter_json=json.dumps({"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0}),
    )
    db_session.add(base_combo)
    db_session.flush()
    # Clear any prior weekly snapshots in the test DB so weekly budget starts fresh
    db_session.query(LearningVersionSnapshot).delete(synchronize_session=False)
    # Current live combo has modest benchmark (+0.30R, CI width 0.20R) so new variant beats it by > CI width!
    db_session.add(
        FactoryBacktestResult(
            combination_id=base_combo.id,
            run_id=prior_run.id,
            window_type="WF_OOS",
            trades=100,
            expectancy_r=Decimal("0.3000"),
            expectancy_ci_low=Decimal("0.2000"),
            expectancy_ci_high=Decimal("0.4000"),
            mc_dd95_r=Decimal("6.0000"),
            passed=True,
        )
    )
    db_session.add(CombinationLifecycle(combination_id=base_combo.id, status="LIVE", status_since_utc=now_utc() - timedelta(days=30)))
    db_session.commit()

    orig_params_json = base_combo.params_json

    weekly_res = run_weekly_learning_cycle(
        db_session,
        vault=vault,
        base_combination_id=base_combo.id,
        candidate_param_variants=[{"wick_atr_min": 1.2, "vol_mult_min": 1.8, "entry_type": "MARKET"}],
        factory_config=FactoryValidationConfig(
            min_is_trades=100,
            min_oos_trades_scalp=100,
            min_holdout_trades=30,
            min_deflated_sharpe=0.95,
            fdr_alpha=0.10,
            max_mc_dd95_r=16.0,
            max_single_month_share=0.30,
            require_min_months=4,
            holdout_min_pf=1.10,
            optuna_trials_per_top=0,
            mc_resamples=500,
            seed=888,
        ),
        custom_strategies={planted.id: planted},
        max_changes_per_week=2,
        send_telegram=False,
        equity_dir=tmp_path,
    )

    # 1. Live base combination was NEVER hot-swapped!
    db_session.refresh(base_combo)
    assert base_combo.params_json == orig_params_json
    assert get_combination_status(db_session, base_combo.id) == "LIVE"

    # 2. A BRAND-NEW combination was created, validated, and capped strictly at BACKTEST_PASSED!
    assert len(weekly_res["weekly_changes_applied"]) == 1
    snap_info = weekly_res["weekly_changes_applied"][0]
    new_cid = snap_info["combination_id"]
    assert new_cid != base_combo.id
    assert get_combination_status(db_session, new_cid) == FACTORY_MAX_STATUS == "BACKTEST_PASSED"

    # 3. Cumulative trial count accumulated on top of prior 20 trials (never reset) & holdout logged!
    fac_sum = weekly_res["factory_run_summary"]
    assert fac_sum["total_trials_cumulative"] >= 21
    assert len(fac_sum["holdout_access_log"]) == 1

    # 4. 1-Click Rollback of the NEW_COMBINATION snapshot retires the new combo and keeps base LIVE!
    rb = rollback_learning_version(db_session, snapshot_id=snap_info["snapshot_id"], rolled_back_by="Tushar")
    assert rb["target_entity_id"] == new_cid
    assert get_combination_status(db_session, new_cid) == "RETIRED"
    assert get_combination_status(db_session, base_combo.id) == "LIVE"


# ---------------------------------------------------------------------------
# Phase 6 Rule 4: Max-2-Changes/Week, Rule Rollback, Weekly Report & API
# ---------------------------------------------------------------------------


def test_max_two_changes_per_week_exact_rollback_and_weekly_report_api(db_session):
    db_session.query(LearningVersionSnapshot).delete(synchronize_session=False)
    db_session.query(LearnedPairRule).filter(LearnedPairRule.rule_code.like("P6_HARM_%")).delete(synchronize_session=False)
    db_session.commit()

    # Seed 3 harmful LIVE learned rules (each missed more winner R than avoided loss R)
    rule_ids = []
    for k in range(3):
        code = f"P6_HARM_{k}"
        rule = LearnedPairRule(
            rule_code=code,
            symbol="GOLD#",
            mode="SCALP",
            status="LIVE",
            condition_json=json.dumps({"field": "spread_pct_of_sl", "op": ">", "value": 10 + k}),
            action_json=json.dumps({"decision": "BLOCK"}),
        )
        db_session.add(rule)
        db_session.flush()
        rule_ids.append(rule.id)
        for j in range(12):
            db_session.add(
                TradeFeature(
                    symbol="GOLD#",
                    mode="SCALP",
                    direction="BUY",
                    status="BLOCKED",
                    blocked_by_gate="LEARNED_RULE",
                    blocked_by_rule_code=code,
                    would_have_r=Decimal("1.20" if j < 10 else "-0.50"),  # blocks winners!
                    entry_time_utc=now_utc() - timedelta(hours=j + 1),
                )
            )
    db_session.commit()

    # Weekly run MUST apply at most 2 changes and defer the 3rd (max_changes_per_week=2)
    with patch("backend.app.ai_brain.telegram_notifier.telegram_notifier.dispatch_fire_and_forget") as mock_tg:
        wres = run_weekly_learning_cycle(db_session, max_changes_per_week=2, send_telegram=True)
        assert len(wres["weekly_changes_applied"]) == 2
        assert len(wres["weekly_changes_deferred"]) == 1
        assert wres["weekly_changes_deferred"][0]["reason"] == "WEEKLY_CHANGE_CAP_REACHED"
        assert wres["telegram_dispatched"] is True
        assert mock_tg.call_count >= 1
        assert "Weekly Learning Report" in wres["report_text"]

    # First 2 rules became DEPRECATED; 3rd stayed LIVE due to weekly cap
    r0 = db_session.query(LearnedPairRule).filter_by(id=rule_ids[0]).first()
    r2 = db_session.query(LearnedPairRule).filter_by(id=rule_ids[2]).first()
    assert r0.status == "DEPRECATED"
    assert r2.status == "LIVE"

    # 1-Click Rollback via API restores exact previous state (DEPRECATED -> LIVE) and rejects double rollback
    from backend.app.api.server import create_app

    app = create_app(enable_lifespan_tasks=False)
    token = ensure_api_auth_token()
    headers = {"Authorization": f"Bearer {token}"}
    snap_id = wres["weekly_changes_applied"][0]["snapshot_id"]

    with TestClient(app) as client:
        rv = client.get("/api/learning/versions", headers=headers)
        assert rv.status_code == 200
        assert len(rv.json()["versions"]) >= 2

        rb_resp = client.post(
            f"/api/learning/versions/{snap_id}/rollback",
            json={"rolled_back_by": "Tushar"},
            headers=headers,
        )
        assert rb_resp.status_code == 200
        assert rb_resp.json()["restored_state"]["status"] == "LIVE"

        # Exact previous state restored in DB (end prior InnoDB repeatable-read snapshot first)
        db_session.commit()
        db_session.refresh(r0)
        assert r0.status == "LIVE"

        # Double rollback rejected cleanly (400)
        rb_again = client.post(
            f"/api/learning/versions/{snap_id}/rollback",
            json={"rolled_back_by": "Tushar"},
            headers=headers,
        )
        assert rb_again.status_code == 400

        # Live-performance & weekly report endpoints return 200
        assert client.get("/api/learning/live-performance", headers=headers).status_code == 200
        wr_resp = client.post("/api/learning/weekly-report", json={"send_telegram": False}, headers=headers)
        assert wr_resp.status_code == 200
        assert "AIBrain Weekly Learning Report" in wr_resp.json()["report_text"]
