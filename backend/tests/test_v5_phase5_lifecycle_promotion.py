"""AIBrain V5 Phase 5 — Lifecycle & Promotion (Section 9) Acceptance Tests.

Verifies ALL Phase 5 rules:
  1. SHADOW (signal-only, zero orders) requires >= 14 days (2 weeks) AND >= 30 resolved
     signals within OOS CI before DEMO is allowed.
  2. DEMO requires >= 30 closed DEMO trades inside backtest 95% CI before proposing LIVE_SMALL.
  3. LIVE_SMALL & LIVE strictly require manual human approval via API/UI logged with timestamp.
     Every automated promotion attempt FAILS (including auto_evaluate_lifecycle, automated
     caller/actor names, manual_approval=False, missing typed confirmation, stage skipping).
  4. Automatic demotion to PROBATION (when live expectancy drops below OOS CI OR drawdown
     exceeds 1.5x MC DD95) and PROBATION -> RETIRED after 30 trades without recovery.
     Demotion is automatic; promotion never is.
  5. Zero bypass: all DEMO orders route through RiskGovernor and GateChain; SHADOW never
     sends orders; DEMO combos never execute on a LIVE account.
  6. Account stays DEMO by default; promoting a combo does not flip account_type to LIVE;
     extended live_edge_gate requires >= 1 LIVE_SMALL/LIVE combination for LIVE AUTO.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest

from backend.app.ai_brain.learning.scorecard_engine import check_live_edge_gate
from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import (
    AppSettings,
    Combination,
    CombinationLifecycle,
    FactoryBacktestResult,
    FactoryRun,
    RiskGovernorState,
    TradeFeature,
    TradeLedger,
)
from backend.app.strategy_factory.promotion_manager import (
    InvalidStageTransitionError,
    ManualApprovalRequiredError,
    PromotionCriteriaNotMetError,
    PromotionManager,
    expected_live_confirmation_phrase,
    get_combination_status,
    record_shadow_signal,
    resolve_shadow_signal,
)


def _seed_backtest_passed_combo(
    db,
    *,
    oos_exp: float = 0.45,
    oos_ci_low: float = 0.20,
    oos_ci_high: float = 0.70,
    mc_dd95_r: float = 6.0,
    symbol: str = "GOLD#",
    status: str = "BACKTEST_PASSED",
    status_since: datetime | None = None,
) -> Combination:
    run = FactoryRun(
        strategy_family="phase5_test_family",
        symbol=symbol,
        timeframe="M15",
        data_version="test-v1",
        n_trials=10,
        total_trials_cumulative=10,
        status="COMPLETED",
    )
    db.add(run)
    db.flush()

    combo = Combination(
        combo_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        strategy_id="ema_pullback_v1",
        params_json="{}",
        symbol=symbol,
        signal_tf="M15",
        trigger_tf="M15",
        htf_filter="H1",
        session_window="LONDON",
        entry_rule_json="{}",
        sl_rule_json="{}",
        tp_rule_json="{}",
        exit_profile_json="{}",
    )
    db.add(combo)
    db.flush()

    db.add(
        FactoryBacktestResult(
            combination_id=combo.id,
            run_id=run.id,
            window_type="WF_OOS",
            trades=120,
            win_rate=Decimal("0.5800"),
            expectancy_r=Decimal(f"{oos_exp:.4f}"),
            expectancy_ci_low=Decimal(f"{oos_ci_low:.4f}"),
            expectancy_ci_high=Decimal(f"{oos_ci_high:.4f}"),
            profit_factor=Decimal("1.8500"),
            mc_dd95_r=Decimal(f"{mc_dd95_r:.4f}"),
            score=Decimal("5.5000"),
            passed=True,
        )
    )
    db.add(
        CombinationLifecycle(
            combination_id=combo.id,
            status=status,
            status_since_utc=status_since or now_utc(),
            reason="Seeded for Phase 5 test",
        )
    )
    db.commit()
    return combo


def _seed_closed_trades(
    db,
    *,
    combination_id: int,
    r_values: list[float],
    account_type: str = "DEMO",
    start_time: datetime | None = None,
    slippage_points: int = 5,
    entry_spread_points: int = 20,
) -> None:
    t0 = start_time or (now_utc() - timedelta(days=5))
    base_pid = 800000 + combination_id * 1000
    for idx, r_val in enumerate(r_values):
        opened = t0 + timedelta(minutes=idx * 30)
        closed = opened + timedelta(minutes=15)
        db.add(
            TradeLedger(
                account_type=account_type,
                position_id=base_pid + idx,
                symbol="GOLD#",
                direction="BUY",
                mode="SCALP",
                status="CLOSED",
                lots=Decimal("0.05"),
                initial_lots=Decimal("0.05"),
                entry_price=Decimal("2650.00"),
                sl=Decimal("2645.00"),
                initial_sl=Decimal("2645.00"),
                tp1=Decimal("2657.50"),
                tp2=Decimal("2662.50"),
                exit_price=Decimal(str(round(2650.0 + r_val * 5.0, 2))),
                entry_spread_points=entry_spread_points,
                slippage_points=slippage_points,
                net_pnl=Decimal(f"{r_val * 25.0:.2f}"),
                r_multiple=Decimal(f"{r_val:.2f}"),
                combination_id=combination_id,
                opened_at_utc=opened,
                closed_at_utc=closed,
            )
        )
    db.commit()


# ---------------------------------------------------------------------------
# 1. SHADOW (Signal-Only, Zero Orders) + 2 Weeks AND 30 Signals Before DEMO
# ---------------------------------------------------------------------------


def test_shadow_is_signal_only_and_requires_2_weeks_and_30_signals_for_demo(db_session):
    pm = PromotionManager()
    t0 = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)
    combo = _seed_backtest_passed_combo(db_session, status="BACKTEST_PASSED", status_since=t0)

    # Manual transition BACKTEST_PASSED -> SHADOW
    res_sh = pm.promote_combination(
        db_session,
        combination_id=combo.id,
        target_status="SHADOW",
        approved_by="Tushar",
        manual_approval=True,
        now_dt=t0,
    )
    assert res_sh["status"] == "SHADOW"

    # Dispatching a signal in SHADOW MUST NEVER call order_executor (signal-only!)
    with patch("backend.app.mt5_bridge.order_executor.order_executor.execute_auto_order", new_callable=AsyncMock) as mock_exec:
        disp = asyncio.run(
            pm.dispatch_combination_signal(
                db_session,
                combination_id=combo.id,
                symbol="GOLD#",
                direction="BUY",
                entry_price=2650.0,
                sl=2645.0,
                tp1=2657.5,
                tp2=2662.5,
                now_dt=t0 + timedelta(hours=1),
            )
        )
        assert disp["status"] == "SHADOW_LOGGED_ONLY"
        assert disp["dispatched"] is False
        mock_exec.assert_not_called()

    # Log 30 resolved shadow signals with strong expectancy (+0.45R inside OOS CI)
    # (1 already logged above -> resolve it + add 29 more)
    resolve_shadow_signal(db_session, signal_id=disp["shadow_signal_id"], counterfactual_r=0.45)
    for k in range(29):
        sig = record_shadow_signal(
            db_session,
            combination_id=combo.id,
            symbol="GOLD#",
            direction="BUY",
            entry_price=2650.0,
            sl=2645.0,
            tp1=2657.5,
            tp2=2662.5,
            signal_time_utc=t0 + timedelta(hours=2 + k * 4),
        )
        resolve_shadow_signal(db_session, signal_id=sig.id, counterfactual_r=0.45 if k % 3 != 0 else -0.20)
    db_session.commit()

    # After 10 days (< 14 days / 2 weeks): MUST FAIL even with 30 signals!
    with pytest.raises(PromotionCriteriaNotMetError, match="SHADOW_MIN_DAYS_NOT_MET"):
        pm.promote_combination(
            db_session,
            combination_id=combo.id,
            target_status="DEMO",
            approved_by="Tushar",
            manual_approval=True,
            now_dt=t0 + timedelta(days=10),
        )

    # Check a second combo with 15 days elapsed but only 20 signals -> MUST FAIL!
    combo2 = _seed_backtest_passed_combo(db_session, status="SHADOW", status_since=t0)
    for k in range(20):
        s2 = record_shadow_signal(
            db_session,
            combination_id=combo2.id,
            symbol="GOLD#",
            direction="BUY",
            entry_price=2650.0,
            sl=2645.0,
            tp1=2657.5,
            tp2=2662.5,
            signal_time_utc=t0 + timedelta(hours=k * 6),
        )
        resolve_shadow_signal(db_session, signal_id=s2.id, counterfactual_r=0.50)
    db_session.commit()
    with pytest.raises(PromotionCriteriaNotMetError, match="SHADOW_MIN_SIGNALS_NOT_MET"):
        pm.promote_combination(
            db_session,
            combination_id=combo2.id,
            target_status="DEMO",
            approved_by="Tushar",
            manual_approval=True,
            now_dt=t0 + timedelta(days=15),
        )

    # After >= 14 days AND >= 30 resolved signals inside OOS CI -> DEMO succeeds!
    res_demo = pm.promote_combination(
        db_session,
        combination_id=combo.id,
        target_status="DEMO",
        approved_by="Tushar",
        manual_approval=True,
        now_dt=t0 + timedelta(days=14, hours=1),
    )
    assert res_demo["status"] == "DEMO"
    assert res_demo["approved_by"] == "Tushar"
    assert res_demo["approved_at_utc"] is not None


# ---------------------------------------------------------------------------
# 2. DEMO >= 30 Trades Inside 95% CI + Manual Approval Only (Zero Auto-Live!)
# ---------------------------------------------------------------------------


def test_demo_30_trade_gate_and_no_code_path_can_auto_promote_to_live(db_session):
    pm = PromotionManager()
    t0 = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)
    combo = _seed_backtest_passed_combo(
        db_session,
        oos_exp=0.45,
        oos_ci_low=0.20,
        oos_ci_high=0.70,
        mc_dd95_r=6.0,
        status="DEMO",
        status_since=t0,
    )

    # 25 winning DEMO trades (< 30): cannot even be proposed for LIVE_SMALL
    _seed_closed_trades(db_session, combination_id=combo.id, r_values=[0.50] * 25, account_type="DEMO", start_time=t0 + timedelta(hours=1))
    ev_25 = pm.evaluate_combination_eligibility(db_session, combo.id, now_dt=t0 + timedelta(days=20))
    assert ev_25["eligible_for_proposal"] is False
    assert any("DEMO_MIN_TRADES_NOT_MET" in b for b in ev_25["promotion_blockers"])

    with pytest.raises(PromotionCriteriaNotMetError, match="DEMO_MIN_TRADES_NOT_MET"):
        pm.promote_combination(
            db_session,
            combination_id=combo.id,
            target_status="LIVE_SMALL",
            approved_by="Tushar",
            manual_approval=True,
            confirmation_text=expected_live_confirmation_phrase(combo.id, "LIVE_SMALL"),
            now_dt=t0 + timedelta(days=20),
        )

    # Add 5 more DEMO trades -> 30 trades, all inside OOS 95% CI (+0.50R in [0.20, 0.70])
    _seed_closed_trades(
        db_session,
        combination_id=combo.id,
        r_values=[0.50] * 5,
        account_type="DEMO",
        start_time=t0 + timedelta(days=10),
    )
    ev_30 = pm.evaluate_combination_eligibility(db_session, combo.id, now_dt=t0 + timedelta(days=20))
    assert ev_30["eligible_for_proposal"] is True
    assert ev_30["next_stage"] == "LIVE_SMALL"

    # --- TRY EVERY AUTOMATED PROMOTION PATH: EVERY SINGLE ONE MUST FAIL! ---
    # (a) Automatic lifecycle evaluator MUST NOT promote
    auto_res = pm.auto_evaluate_lifecycle(db_session, now_dt=t0 + timedelta(days=20))
    assert auto_res["auto_promotions_count"] == 0
    assert get_combination_status(db_session, combo.id) == "DEMO"

    # (b) manual_approval=False MUST FAIL
    with pytest.raises(ManualApprovalRequiredError):
        pm.promote_combination(
            db_session,
            combination_id=combo.id,
            target_status="LIVE_SMALL",
            approved_by="Tushar",
            manual_approval=False,
            confirmation_text=expected_live_confirmation_phrase(combo.id, "LIVE_SMALL"),
        )

    # (c) Automated actor name ('auto' / 'system' / 'scheduler') MUST FAIL
    for bad_actor in ("auto", "system", "scheduler", "factory", "bot", ""):
        with pytest.raises(ManualApprovalRequiredError):
            pm.promote_combination(
                db_session,
                combination_id=combo.id,
                target_status="LIVE_SMALL",
                approved_by=bad_actor,
                manual_approval=True,
                confirmation_text=expected_live_confirmation_phrase(combo.id, "LIVE_SMALL"),
            )

    # (d) Automated caller MUST FAIL even with human name + confirmation
    with pytest.raises(ManualApprovalRequiredError):
        pm.promote_combination(
            db_session,
            combination_id=combo.id,
            target_status="LIVE_SMALL",
            approved_by="Tushar",
            manual_approval=True,
            confirmation_text=expected_live_confirmation_phrase(combo.id, "LIVE_SMALL"),
            caller="nightly_job",
        )

    # (e) Missing or wrong typed confirmation phrase MUST FAIL
    with pytest.raises(ManualApprovalRequiredError):
        pm.promote_combination(
            db_session,
            combination_id=combo.id,
            target_status="LIVE_SMALL",
            approved_by="Tushar",
            manual_approval=True,
            confirmation_text="YES APPROVE",
        )

    # (f) Stage skipping BACKTEST_PASSED -> LIVE_SMALL MUST FAIL
    combo_skip = _seed_backtest_passed_combo(db_session, status="BACKTEST_PASSED", status_since=t0)
    with pytest.raises(InvalidStageTransitionError):
        pm.promote_combination(
            db_session,
            combination_id=combo_skip.id,
            target_status="LIVE_SMALL",
            approved_by="Tushar",
            manual_approval=True,
            confirmation_text=expected_live_confirmation_phrase(combo_skip.id, "LIVE_SMALL"),
        )

    # Status is STILL DEMO after every failed automated attempt!
    assert get_combination_status(db_session, combo.id) == "DEMO"

    # (g) API manual approval WITH typed confirmation SUCCEEDS & logs timestamp, while account stays DEMO!
    from backend.app.api.server import create_app

    app = create_app(enable_lifespan_tasks=False)
    token = ensure_api_auth_token()
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        # API rejects missing manual_approval (409)
        r_bad = client.post(
            f"/api/factory/combinations/{combo.id}/promote",
            json={"target_status": "LIVE_SMALL", "approved_by": "Tushar", "manual_approval": False},
            headers=headers,
        )
        assert r_bad.status_code == 409

        # API accepts explicit manual approval with exact typed phrase
        r_ok = client.post(
            f"/api/factory/combinations/{combo.id}/promote",
            json={
                "target_status": "LIVE_SMALL",
                "approved_by": "Tushar",
                "manual_approval": True,
                "confirmation_text": expected_live_confirmation_phrase(combo.id, "LIVE_SMALL"),
                "reason": "Verified 30 DEMO trades inside OOS 95% CI",
            },
            headers=headers,
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "LIVE_SMALL"
        assert body["approved_by"] == "Tushar"
        assert body["approved_at_utc"] is not None

        # Eligibility endpoint works
        r_el = client.get(f"/api/factory/combinations/{combo.id}/eligibility", headers=headers)
        assert r_el.status_code == 200
        assert r_el.json()["status"] == "LIVE_SMALL"
        assert r_el.json()["next_stage"] == "LIVE"

    # Promoting combination to LIVE_SMALL MUST NOT flip AppSettings.active_account_type from DEMO!
    st = db_session.query(AppSettings).filter_by(id=1).first()
    assert st.active_account_type == "DEMO"

    # LIVE_SMALL -> LIVE requires >= 50 LIVE_SMALL trades + manual approval + APPROVE LIVE <id>
    _seed_closed_trades(
        db_session,
        combination_id=combo.id,
        r_values=[0.40] * 50,
        account_type="LIVE",
        start_time=now_utc() + timedelta(minutes=5),
    )
    res_live = pm.promote_combination(
        db_session,
        combination_id=combo.id,
        target_status="LIVE",
        approved_by="Tushar",
        manual_approval=True,
        confirmation_text=expected_live_confirmation_phrase(combo.id, "LIVE"),
        now_dt=now_utc() + timedelta(days=3),
    )
    assert res_live["status"] == "LIVE"
    assert res_live["approved_by"] == "Tushar"
    assert res_live["approved_at_utc"] is not None


# ---------------------------------------------------------------------------
# 3. Automatic Demotion to PROBATION & RETIRED (CI Drop or DD > 1.5x MC DD95)
# ---------------------------------------------------------------------------


def test_automatic_demotion_on_ci_drop_dd_breach_and_probation_timeout(db_session):
    pm = PromotionManager()
    t0 = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)

    # Case A: Live expectancy drops below backtest OOS 95% CI (0.25R) -> auto-demote to PROBATION
    combo_ci = _seed_backtest_passed_combo(
        db_session, oos_exp=0.50, oos_ci_low=0.25, oos_ci_high=0.75, mc_dd95_r=8.0, status="DEMO", status_since=t0
    )
    _seed_closed_trades(
        db_session,
        combination_id=combo_ci.id,
        r_values=[-0.40, 0.20, -0.50, -0.30, 0.10, -0.40, -0.20, 0.10, -0.30, -0.25, -0.15, 0.05],
        account_type="DEMO",
        start_time=t0 + timedelta(hours=1),
    )

    # Case B: Drawdown exceeds 1.5x MC DD95 (MC DD95 = 4.0R -> limit = 6.0R; 7x -1.0R = 7.0R DD!) -> immediate PROBATION
    combo_dd = _seed_backtest_passed_combo(
        db_session, oos_exp=0.45, oos_ci_low=0.20, oos_ci_high=0.70, mc_dd95_r=4.0, status="LIVE_SMALL", status_since=t0
    )
    _seed_closed_trades(
        db_session,
        combination_id=combo_dd.id,
        r_values=[-1.0] * 7,
        account_type="LIVE",
        start_time=t0 + timedelta(hours=1),
    )

    # Case C: Already in PROBATION for 30 trades without recovering -> auto-demote to RETIRED
    combo_prob = _seed_backtest_passed_combo(
        db_session, oos_exp=0.45, oos_ci_low=0.25, oos_ci_high=0.70, mc_dd95_r=10.0, status="PROBATION", status_since=t0
    )
    _seed_closed_trades(
        db_session,
        combination_id=combo_prob.id,
        r_values=[-0.10, 0.05] * 15,  # 30 trades, mean = -0.025R < 0.25R
        account_type="LIVE",
        start_time=t0 + timedelta(hours=1),
    )

    out = pm.auto_evaluate_lifecycle(db_session, now_dt=t0 + timedelta(days=10))
    assert out["auto_promotions_count"] == 0

    assert get_combination_status(db_session, combo_ci.id) == "PROBATION"
    assert get_combination_status(db_session, combo_dd.id) == "PROBATION"
    assert get_combination_status(db_session, combo_prob.id) == "RETIRED"

    # Verify PROBATION risk multiplier is strictly reduced (<= 0.25x or paused)
    ok_p, _, mult_p, _ = pm.resolve_stage_risk_params(db_session, combo_dd.id, base_risk_pct=0.50, learned_multiplier=1.0)
    assert (not ok_p) or (mult_p <= 0.25)


# ---------------------------------------------------------------------------
# 4. Zero Bypass: DEMO Orders MUST Route Through RiskGovernor & GateChain
# ---------------------------------------------------------------------------


def test_demo_orders_route_through_risk_governor_and_gate_chain_with_no_bypass(db_session):
    pm = PromotionManager()
    combo = _seed_backtest_passed_combo(db_session, status="DEMO")

    # Trip RiskGovernor daily loss halt on DEMO -> DEMO combination signal MUST be blocked!
    st = db_session.query(AppSettings).filter_by(id=1).first()
    st.active_account_type = "DEMO"
    st.execution_mode = "AUTO"
    db_session.add(
        RiskGovernorState(
            account_type="DEMO",
            daily_anchor_utc=now_utc() - timedelta(hours=1),
            daily_baseline_equity=Decimal("10000.00"),
            weekly_anchor_utc=now_utc() - timedelta(days=1),
            weekly_baseline_equity=Decimal("10000.00"),
            peak_equity=Decimal("10000.00"),
            daily_halt_until_utc=now_utc() + timedelta(hours=6),
            last_breach_reason="DAILY_LOSS_LIMIT_BREACHED",
        )
    )
    db_session.commit()

    # Use a Tuesday 14:00 UTC timestamp inside London-NY overlap so session/weekend pass and RiskGovernor is tested
    tue_14 = datetime(2026, 3, 3, 14, 0, tzinfo=timezone.utc)
    with patch("backend.app.mt5_bridge.order_executor.order_executor.execute_auto_order", new_callable=AsyncMock) as mock_exec:
        blocked = asyncio.run(
            pm.dispatch_combination_signal(
                db_session,
                combination_id=combo.id,
                symbol="GOLD#",
                direction="BUY",
                entry_price=2650.0,
                sl=2645.0,
                tp1=2658.0,
                tp2=2665.0,
                spread_points=18,
                htf_bias_consensus="BULLISH",
                m15_atr_14=3.0,
                now_dt=tue_14,
            )
        )
        assert blocked["dispatched"] is False
        mock_exec.assert_not_called()

    # DEMO combo is also blocked if account is switched to LIVE
    st.active_account_type = "LIVE"
    db_session.commit()
    with patch("backend.app.mt5_bridge.order_executor.order_executor.execute_auto_order", new_callable=AsyncMock) as mock_exec:
        mismatch = asyncio.run(
            pm.dispatch_combination_signal(
                db_session,
                combination_id=combo.id,
                symbol="GOLD#",
                direction="BUY",
                entry_price=2650.0,
                sl=2645.0,
                tp1=2658.0,
                tp2=2665.0,
                now_dt=tue_14,
            )
        )
        assert mismatch["status"] == "BLOCKED_ACCOUNT_STAGE_MISMATCH"
        assert mismatch["dispatched"] is False
        mock_exec.assert_not_called()
    st.active_account_type = "DEMO"
    db_session.commit()


# ---------------------------------------------------------------------------
# 5. Extended live_edge_gate Requires >= 1 LIVE_SMALL / LIVE Combination
# ---------------------------------------------------------------------------


def test_extended_live_edge_gate_requires_approved_live_combination(db_session):
    """AUTO on LIVE requires BOTH positive rolling edge CI AND >= 1 combo in LIVE_SMALL/LIVE."""
    # Clear any prior live combos and seed 25 positive forward TradeFeature rows so global edge is proven
    db_session.query(CombinationLifecycle).delete(synchronize_session=False)
    db_session.query(TradeFeature).delete(synchronize_session=False)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    st.live_edge_gate_enabled = True
    st.live_edge_gate_override_until_utc = None
    for i in range(25):
        db_session.add(
            TradeFeature(
                symbol="GOLD#",
                mode="SCALP",
                direction="BUY",
                source="LIVE",
                status="TAKEN",
                entry_time_utc=now_utc() - timedelta(hours=30 - i),
                realized_r=Decimal("0.80" if i % 4 != 0 else "-0.30"),
            )
        )
    db_session.commit()

    # 0 combinations in LIVE_SMALL/LIVE -> LIVE AUTO MUST be blocked!
    chk_before = check_live_edge_gate(db_session, account_type="LIVE", execution_mode="AUTO")
    assert chk_before["allowed"] is False
    assert chk_before["status_code"] == "LIVE_EDGE_GATE_NO_LIVE_COMBINATION"

    # DEMO is never blocked by live_edge_gate
    chk_demo = check_live_edge_gate(db_session, account_type="DEMO", execution_mode="AUTO")
    assert chk_demo["allowed"] is True

    # Once a combination is approved into LIVE_SMALL -> LIVE AUTO is allowed!
    _seed_backtest_passed_combo(db_session, status="LIVE_SMALL")
    chk_after = check_live_edge_gate(db_session, account_type="LIVE", execution_mode="AUTO")
    assert chk_after["allowed"] is True
    assert chk_after["live_combinations_count"] >= 1
