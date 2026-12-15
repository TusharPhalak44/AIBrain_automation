"""AI Strategy Lab & Safety Hardening Acceptance Tests.

Covers:
  Safety Fixes:
    1. Vault "Send to SHADOW" goes through PromotionManager (no direct LIVE deploy).
    2. Strategies with <100 trades show INSUFFICIENT_EVIDENCE, cannot be ranked or promoted;
       displayed Profit Factor is capped (never 99 / 99.99).
    3. LIVE badge appears ONLY when lifecycle stage in `combination_lifecycle` is LIVE or LIVE_SMALL.
    4. Header risk guardrails reflect actual RiskGovernor SL open risk % vs RiskGovernor 2.00% cap
       and 0.10% LIVE_SMALL cap (not legacy 5.00% / 2.50%).
  AI Strategy Lab:
    5. Random-walk data produces ZERO promotions from the autonomous AI loop + global trials accumulate.
    6. No AI path can create a LIVE or LIVE_SMALL stage.
    7. Operator DONT rules filter out matching proposals BEFORE factory testing (0 trials consumed),
       and operator rejections + rules feed into the next generation context.
    8. Free-form Python AST gate rejects mt5_actor/order_executor imports; near-duplicate specs dedupe;
       daily trial budget is enforced.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from backend.app.ai_brain.scheduler import scheduler
from backend.app.api.server import create_app
from backend.app.core.account_state import AccountSnapshot
from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import (
    AIResearchConfig,
    AIStrategyProposal,
    AppSettings,
    BacktestRun,
    Combination,
    CombinationLifecycle,
    FactoryBacktestResult,
    FactoryRun,
    OperatorRule,
    SavedStrategy,
    TradeLedger,
)
from backend.app.db.session import get_db
from backend.app.strategy_factory.data_vault import HoldoutVault
from backend.app.strategy_factory.factory import FactoryValidationConfig
from backend.app.strategy_factory.metrics import MIN_EVIDENCE_TRADES, cap_profit_factor
from backend.app.strategy_factory.promotion_manager import (
    ManualApprovalRequiredError,
    promotion_manager,
)
from backend.app.strategy_factory.research_scheduler import (
    AIResearchScheduler,
    get_global_trials_total,
    get_or_create_research_config,
)
from backend.app.strategy_factory.strategy_generator import (
    StrategyGenerator,
    build_research_context,
    validate_ai_python_strategy,
)
from backend.tests.synthetic_generators import generate_random_walk_ohlcv


def _make_client(db_session) -> TestClient:
    app = create_app(enable_lifespan_tasks=False)
    app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(app, headers={"Authorization": f"Bearer {ensure_api_auth_token()}"})


def _seed_factory_combination(
    db_session,
    *,
    combo_hash: str,
    symbol: str = "GOLD#",
    strategy_id: str = "liquidity_sweep_fvg_v1",
    status: str = "BACKTEST_PASSED",
    trades: int = 120,
    pf: float = 2.1,
) -> Combination:
    run = FactoryRun(
        strategy_family=f"test:{strategy_id}",
        symbol=symbol,
        timeframe="M15",
        started_at_utc=now_utc(),
        finished_at_utc=now_utc(),
        data_version="test_v1",
        code_version_git_sha="test",
        n_trials=1,
        total_trials_cumulative=1,
        status="COMPLETED",
    )
    db_session.add(run)
    db_session.flush()

    combo = Combination(
        combo_hash=combo_hash,
        strategy_id=strategy_id,
        symbol=symbol,
        signal_tf="M15",
        trigger_tf="M15",
        htf_filter="H1",
        session_window="LONDON",
        params_json="{}",
        entry_rule_json="{}",
        sl_rule_json="{}",
        tp_rule_json="{}",
        exit_profile_json='{"trail_mode":"HWM_TIERS"}',
        regime_filter_json="{}",
    )
    db_session.add(combo)
    db_session.flush()

    res = FactoryBacktestResult(
        combination_id=combo.id,
        run_id=run.id,
        window_type="WF_OOS",
        trades=trades,
        win_rate=Decimal("0.5500"),
        avg_win_r=Decimal("1.5000"),
        avg_loss_r=Decimal("-1.0000"),
        expectancy_r=Decimal("0.3750"),
        expectancy_ci_low=Decimal("0.1500"),
        expectancy_ci_high=Decimal("0.6000"),
        profit_factor=Decimal(str(pf)),
        sharpe=Decimal("2.1000"),
        sortino=Decimal("3.0000"),
        deflated_sharpe=Decimal("0.9800"),
        max_dd_r=Decimal("5.0000"),
        max_dd_pct=Decimal("4.5000"),
        mc_dd95_r=Decimal("8.0000"),
        net_pnl_usd=Decimal("1250.00"),
        fdr_q=Decimal("0.0200"),
        score=Decimal("1.8500"),
        passed=trades >= MIN_EVIDENCE_TRADES,
    )
    db_session.add(res)

    lc = CombinationLifecycle(
        combination_id=combo.id,
        status=status,
        status_since_utc=now_utc(),
        reason="Seeded for test",
        approved_by="operator" if status in ("LIVE", "LIVE_SMALL") else None,
    )
    db_session.add(lc)
    db_session.commit()
    db_session.refresh(combo)
    return combo


# ==============================================================================
# SAFETY FIXES 1, 2, 3: Vault Send-to-SHADOW, <100 Trades Evidence, PF Cap, LIVE Badge
# ==============================================================================

def test_safety_vault_evidence_pf_cap_live_badge_and_send_to_shadow(db_session):
    client = _make_client(db_session)

    # 1. PF cap never shows 99 / 99.99
    assert cap_profit_factor(99.0) == 10.0
    assert cap_profit_factor(99.99) == 10.0
    assert cap_profit_factor(float("inf")) == 0.0
    assert cap_profit_factor(2.345) == 2.345

    valid_code = (
        "def evaluate(df, params):\n"
        "    return None\n"
    )

    # Seed a <100 trade vault strategy with bogus is_active_live=True and PF=99.00
    s_low = SavedStrategy(
        name="LowSample_BogusLive",
        strategy_code=valid_code,
        mode="SCALP",
        planning_tf="M15",
        execution_tf="M5",
        symbols_json='["GOLD#"]',
        tested_net_pnl=Decimal("999.00"),
        profit_factor=Decimal("99.00"),
        win_rate_pct=Decimal("95.00"),
        total_r=Decimal("20.00"),
        max_drawdown_pct=Decimal("1.00"),
        sample_trades_count=18,
        test_source="BACKTEST_XM",
        is_active_live=True,  # Legacy flag MUST NOT produce LIVE badge without combination_lifecycle!
    )
    db_session.add(s_low)

    # Seed a >=100 trade combination in BACKTEST_PASSED + linked vault strategy
    combo_pass = _seed_factory_combination(
        db_session,
        combo_hash="a" * 64,
        status="BACKTEST_PASSED",
        trades=145,
        pf=99.0,  # Will be capped on serialization
    )
    s_good = SavedStrategy(
        name="Validated_Factory_Strat",
        strategy_code=valid_code,
        mode="SCALP",
        planning_tf="M15",
        execution_tf="M5",
        symbols_json='["GOLD#"]',
        tested_net_pnl=Decimal("420.00"),
        profit_factor=Decimal("99.00"),
        win_rate_pct=Decimal("58.00"),
        total_r=Decimal("15.00"),
        max_drawdown_pct=Decimal("4.20"),
        sample_trades_count=145,
        test_source="BACKTEST_XM",
        is_active_live=False,
        combination_id=combo_pass.id,
    )
    db_session.add(s_good)

    # Seed a LIVE_SMALL combination + linked vault strategy -> ONLY this gets LIVE badge!
    combo_live = _seed_factory_combination(
        db_session,
        combo_hash="b" * 64,
        status="LIVE_SMALL",
        trades=160,
        pf=2.2,
    )
    s_live = SavedStrategy(
        name="Approved_LiveSmall_Strat",
        strategy_code=valid_code,
        mode="SCALP",
        planning_tf="M15",
        execution_tf="M5",
        symbols_json='["GOLD#"]',
        tested_net_pnl=Decimal("300.00"),
        profit_factor=Decimal("2.20"),
        win_rate_pct=Decimal("57.00"),
        total_r=Decimal("12.00"),
        max_drawdown_pct=Decimal("3.50"),
        sample_trades_count=160,
        test_source="BACKTEST_XM",
        is_active_live=False,
        combination_id=combo_live.id,
    )
    db_session.add(s_live)

    # Seed a <100 trade combination in factory leaderboard -> unranked & cannot promote
    combo_low = _seed_factory_combination(
        db_session,
        combo_hash="c" * 64,
        status="BACKTEST_PASSED",
        trades=35,
        pf=99.0,
    )
    db_session.commit()

    # Check GET /api/ai-brain/saved-strategies
    resp = client.get("/api/ai-brain/saved-strategies")
    assert resp.status_code == 200
    by_name = {x["name"]: x for x in resp.json()}

    low_item = by_name["LowSample_BogusLive"]
    assert low_item["insufficient_evidence"] is True
    assert low_item["evidence_status"] == "INSUFFICIENT_EVIDENCE"
    assert low_item["rank"] is None
    assert low_item["can_promote"] is False
    assert low_item["profit_factor"] <= 10.0  # Never 99!
    assert low_item["is_active_live"] is False  # Bogus legacy flag ignored!

    good_item = by_name["Validated_Factory_Strat"]
    assert good_item["insufficient_evidence"] is False
    assert good_item["rank"] is not None
    assert good_item["can_promote"] is True
    assert good_item["profit_factor"] <= 10.0
    assert good_item["is_active_live"] is False
    assert good_item["lifecycle_stage"] == "BACKTEST_PASSED"

    live_item = by_name["Approved_LiveSmall_Strat"]
    assert live_item["is_active_live"] is True
    assert live_item["lifecycle_stage"] == "LIVE_SMALL"

    # Low-trade strategy CANNOT be sent to SHADOW
    r_block_low = client.post(f"/api/ai-brain/saved-strategies/{s_low.id}/send-to-shadow", json={})
    assert r_block_low.status_code == 400
    assert "INSUFFICIENT_EVIDENCE" in r_block_low.text

    # Low-trade factory combination CANNOT be promoted via factory endpoint & is unranked on leaderboard
    lb = client.get("/api/factory/leaderboard").json()["items"]
    lb_by_id = {x["combination_id"]: x for x in lb}
    assert lb_by_id[combo_low.id]["insufficient_evidence"] is True
    assert lb_by_id[combo_low.id]["rank"] is None
    assert lb_by_id[combo_low.id]["wf_oos_result"]["profit_factor"] <= 10.0
    r_block_combo = client.post(
        f"/api/factory/combinations/{combo_low.id}/promote",
        json={"target_status": "SHADOW", "approved_by": "operator", "manual_approval": True},
    )
    assert r_block_combo.status_code == 400
    assert "INSUFFICIENT_EVIDENCE" in r_block_combo.text

    # Validated >=100 trade vault strategy moves cleanly to SHADOW via PromotionManager (NEVER LIVE!)
    r_shadow = client.post(
        f"/api/ai-brain/saved-strategies/{s_good.id}/send-to-shadow",
        json={"approved_by": "Tushar", "reason": "Verified 145 trades"},
    )
    assert r_shadow.status_code == 200, r_shadow.text
    assert r_shadow.json()["lifecycle_stage"] == "SHADOW"

    # Verify combination_lifecycle is SHADOW and is_active_live stays False
    resp_after = client.get("/api/ai-brain/saved-strategies").json()
    good_after = {x["name"]: x for x in resp_after}["Validated_Factory_Strat"]
    assert good_after["lifecycle_stage"] == "SHADOW"
    assert good_after["is_active_live"] is False


# ==============================================================================
# SAFETY FIX 4: Header Risk Guardrails Match RiskGovernor Caps (2.0% / 0.1% LIVE_SMALL)
# ==============================================================================

def test_header_risk_guardrails_match_risk_governor_caps(db_session):
    st = db_session.query(AppSettings).filter_by(id=1).first()
    assert st is not None
    # Simulate legacy inflated scalp_risk_pct = 5.0% while RiskGovernor caps remain 2.0% / 0.1%
    st.scalp_risk_pct = Decimal("5.00")
    st.swing_risk_pct = Decimal("10.00")
    st.max_total_open_risk_pct = Decimal("2.00")
    st.live_small_risk_pct = Decimal("0.10")
    st.active_account_type = "DEMO"
    db_session.query(TradeLedger).filter(
        TradeLedger.status.in_(["OPEN", "PARTIAL_TP1", "PENDING"]),
        TradeLedger.account_type == "DEMO",
    ).delete(synchronize_session=False)
    db_session.commit()

    # Open position with actual $10 SL risk on $1000 equity (= 1.00% real risk, NOT 5.00%!)
    tr = TradeLedger(
        account_type="DEMO",
        position_id=987654321,
        symbol="BTCUSD#",
        direction="BUY",
        mode="SCALP",
        status="OPEN",
        entry_price=Decimal("90000.00"),
        sl=Decimal("89000.00"),
        initial_sl=Decimal("89000.00"),
        tp1=Decimal("91500.00"),
        tp2=Decimal("92500.00"),
        lots=Decimal("0.01"),
        initial_lots=Decimal("0.01"),
        opened_at_utc=now_utc(),
    )
    db_session.add(tr)
    db_session.commit()

    fake_snap = AccountSnapshot(
        account_type="DEMO",
        balance=1000.0,
        equity=1000.0,
        margin=10.0,
        free_margin=990.0,
        floating_pnl=0.0,
        source="TEST",
        as_of_utc=now_utc(),
        age_seconds=0.0,
        is_stale=False,
    )
    with patch("backend.app.ai_brain.scheduler.account_state_service.get_account_state", return_value=fake_snap):
        gr = scheduler.get_guardrail_status(db=db_session)

    # Max cap MUST match RiskGovernor (2.00%, never legacy 2.50%) and include LIVE_SMALL 0.10%
    assert gr["max_risk_pct"] == 2.0
    assert gr["live_small_risk_pct"] == 0.1
    # Must NOT report inflated 5.00% from scalp_risk_pct
    assert gr["open_risk_pct"] < 2.0


# ==============================================================================
# AI STRATEGY LAB ACCEPTANCE: Random-Walk Zero Promotions + Cumulative Global Trials
# ==============================================================================

def test_ai_loop_random_walk_produces_zero_promotions_and_counts_global_trials(db_session):
    cfg = get_or_create_research_config(db_session)
    cfg.daily_trial_budget = 50
    cfg.auto_test_proposals = True
    cfg.enabled_pairs_json = json.dumps(["GOLD#"])
    cfg.enabled_setups_json = json.dumps(["liquidity_sweep_fvg_v1", "session_breakout_v1"])
    cfg.timeframes_json = json.dumps(["M15"])
    db_session.commit()

    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))
    fast_cfg = FactoryValidationConfig(
        wf_folds=2,
        mc_resamples=100,
        optuna_trials_per_top=0,
        optuna_top_k=0,
        max_workers=1,
        count_global_trials=True,
    )

    trials_before = get_global_trials_total(db_session)
    rw_combo_ids = []
    for seed in (101, 202, 303):
        df_rw = generate_random_walk_ohlcv(n_bars=1200, freq_min=15, seed=seed, start_price=2500.0)
        vault = HoldoutVault.from_dataframe(df_rw, symbol="GOLD#", timeframe="M15")
        out = ai_sched.run_single_cycle(db_session, vault_override=vault, factory_config=fast_cfg, force_execute=True)
        assert out["passed"] is False
        assert out.get("combination_status") not in ("BACKTEST_PASSED", "SHADOW", "DEMO", "LIVE_SMALL", "LIVE")
        if out.get("combination_id"):
            rw_combo_ids.append(out["combination_id"])

    # Verify global trials accumulated across runs
    trials_after = get_global_trials_total(db_session)
    assert trials_after >= trials_before + 3

    # Verify ZERO lifecycle entries from the AI random-walk loop reached BACKTEST_PASSED or any trading stage
    promoted_rows = (
        db_session.query(CombinationLifecycle)
        .filter(
            CombinationLifecycle.combination_id.in_(rw_combo_ids),
            CombinationLifecycle.status.in_(["BACKTEST_PASSED", "SHADOW", "DEMO", "LIVE_SMALL", "LIVE"]),
        )
        .all()
    )
    assert len(promoted_rows) == 0


# ==============================================================================
# AI STRATEGY LAB ACCEPTANCE: No AI Path Can Ever Create LIVE or LIVE_SMALL Stage
# ==============================================================================

def test_no_ai_path_can_create_live_stage(db_session):
    combo_demo = _seed_factory_combination(
        db_session,
        combo_hash="d" * 64,
        status="DEMO",
        trades=150,
    )

    # Every AI / automated caller must be rejected from LIVE_SMALL and LIVE
    for ai_actor in ("ai_research_loop", "ai", "gemini", "strategy_factory", "auto", "scheduler"):
        with pytest.raises(ManualApprovalRequiredError):
            promotion_manager.promote_combination(
                db_session,
                combination_id=combo_demo.id,
                target_status="LIVE_SMALL",
                approved_by=ai_actor,
                manual_approval=True,
                confirmation_text=f"APPROVE LIVE_SMALL {combo_demo.id}",
                caller="ai_research_loop",
            )
        with pytest.raises(ManualApprovalRequiredError):
            promotion_manager.promote_combination(
                db_session,
                combination_id=combo_demo.id,
                target_status="LIVE",
                approved_by=ai_actor,
                manual_approval=True,
                confirmation_text=f"APPROVE LIVE {combo_demo.id}",
                caller="ai_research_loop",
            )

    # Verify status endpoint reports max_ai_stage strictly as BACKTEST_PASSED
    client = _make_client(db_session)
    st = client.get("/api/ai-research/status").json()
    assert st["max_ai_stage"] == "BACKTEST_PASSED"


# ==============================================================================
# AI STRATEGY LAB ACCEPTANCE: Operator DONT Rules Filter Before Testing + Rejections Feed Prompt
# ==============================================================================

def test_operator_dont_rules_filter_matching_proposals_before_factory(db_session):
    client = _make_client(db_session)

    # 1. Add operator DONT rule: starts UNCONFIRMED/INACTIVE until explicitly confirmed!
    r_create = client.post(
        "/api/ai-research/rules",
        json={
            "rule_type": "DONT",
            "rule_text": "Never trade GOLD# during ASIA session due to wide spread chop",
            "scope_pair": "GOLD#",
            "scope_setup": "ALL",
            "scope_session": "ASIA",
            "created_by": "Tushar",
        },
    )
    assert r_create.status_code == 200
    assert r_create.json()["status"] == "PENDING_CONFIRMATION"
    assert r_create.json()["rule"]["active"] is False
    assert r_create.json()["parsed_matcher"]["scope_session"] == "ASIA"
    rule_id = r_create.json()["rule"]["id"]

    # Confirm rule explicitly before it becomes active
    r_conf = client.post(f"/api/ai-research/rules/{rule_id}/confirm", json={"confirmed_by": "Tushar"})
    assert r_conf.status_code == 200
    assert r_conf.json()["rule"]["active"] is True
    assert r_conf.json()["rule"]["confirmed"] is True

    runs_before = db_session.query(FactoryRun).count()
    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))

    # 2. Matching proposal (GOLD# + session_window=ASIA) MUST be filtered BEFORE factory (0 trials!)
    out_asia = ai_sched.run_single_cycle(
        db_session,
        override_raw_spec={
            "symbol": "GOLD#",
            "signal_tf": "M15",
            "strategy_id": "liquidity_sweep_fvg_v1",
            "session_window": "ASIA",
            "htf_filter": "H1",
            "rationale": "Test Asia gold sweep",
        },
        force_execute=True,
    )
    assert out_asia["status"] == "FILTERED_BY_RULE"
    assert out_asia["trials_consumed"] == 0
    assert f"OPERATOR_DONT_RULE#{rule_id}" in (out_asia.get("reason") or "")
    assert db_session.query(FactoryRun).count() == runs_before

    # 3. Proposal with session_window=ALL also includes ASIA -> filtered BEFORE factory!
    out_all = ai_sched.run_single_cycle(
        db_session,
        override_raw_spec={
            "symbol": "GOLD#",
            "signal_tf": "M15",
            "strategy_id": "session_breakout_v1",
            "session_window": "ALL",
            "htf_filter": "H1",
            "rationale": "Test ALL-session gold breakout",
        },
        force_execute=True,
    )
    assert out_all["status"] == "FILTERED_BY_RULE"
    assert out_all["trials_consumed"] == 0
    assert db_session.query(FactoryRun).count() == runs_before

    # 4. Non-matching proposal (GOLD# + LONDON only) passes filter into review queue (force_execute=False)
    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(True, None, {"span_days": 800.0}, "mock_cache", None),
    ):
        out_london = ai_sched.run_single_cycle(
            db_session,
            override_raw_spec={
                "symbol": "GOLD#",
                "signal_tf": "M15",
                "strategy_id": "session_breakout_v1",
                "session_window": "LONDON",
                "htf_filter": "H1",
                "rationale": "London breakout avoiding Asia",
            },
            force_execute=False,
        )
    assert out_london["status"] == "QUEUED_FOR_REVIEW"
    prop_id = out_london["proposal_id"]

    # 5. Near-identical spec dedupe (5% tolerance) blocks duplicate before testing
    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(True, None, {"span_days": 800.0}, "mock_cache", None),
    ):
        out_dup = ai_sched.run_single_cycle(
            db_session,
            override_raw_spec={
                "symbol": "GOLD#",
                "signal_tf": "M15",
                "strategy_id": "session_breakout_v1",
                "session_window": "LONDON",
                "htf_filter": "H1",
                "sl_rule": {"sl_mode": "ATR_MULT", "atr_tf": "M15", "atr_mult": 1.51, "sl_buffer_atr": 0.20},
                "rationale": "Nearly identical London breakout",
            },
            force_execute=True,
        )
    assert out_dup["status"] == "DEDUPED"
    assert out_dup["trials_consumed"] == 0

    # 6. Operator rejects proposal with reason + adds rule -> feeds into next generation context!
    r_rej = client.post(
        f"/api/ai-research/proposals/{prop_id}/review",
        json={
            "action": "REJECT",
            "reason": "Avoid tight stops on London open spike",
            "reviewed_by": "Tushar",
            "add_rule": {
                "rule_type": "DO",
                "rule_text": "Prefer H4 HTF filter on GOLD# London breakouts",
                "scope_pair": "GOLD#",
                "scope_setup": "session_breakout_v1",
                "scope_session": "LONDON",
                "confirmed": True,
            },
        },
    )
    assert r_rej.status_code == 200
    assert r_rej.json()["status"] == "REJECTED"
    assert r_rej.json()["created_rule"]["rule_type"] == "DO"

    ctx = build_research_context(db_session, pairs=["GOLD#"], setups=["session_breakout_v1"])
    assert any("Avoid tight stops" in rej["rejection_reason"] for rej in ctx["operator_rejections"])
    assert any("Prefer H4 HTF filter" in r["rule_text"] for r in ctx["operator_rules"])

    # Deactivate test DONT rule so later tests in the shared test DB are not order-dependent
    rule_obj = db_session.query(OperatorRule).filter_by(id=rule_id).first()
    if rule_obj is not None:
        rule_obj.active = False
        db_session.commit()


# ==============================================================================
# AST ISOLATION & DAILY TRIAL BUDGET ENFORCEMENT
# ==============================================================================

def test_ai_python_ast_blocks_live_execution_imports_and_budget_enforced(db_session):
    bad_mt5 = "from backend.app.mt5_bridge import mt5_actor\ndef evaluate(df, p): return None\n"
    ok1, msg1 = validate_ai_python_strategy(bad_mt5)
    assert ok1 is False
    assert "mt5_actor" in msg1 or "mt5_bridge" in msg1 or "FORBIDDEN" in msg1 or "SANDBOX" in msg1

    bad_exec = "import backend.app.mt5_bridge.order_executor\ndef evaluate(df, p): return None\n"
    ok2, msg2 = validate_ai_python_strategy(bad_exec)
    assert ok2 is False

    good_py = (
        "def evaluate(df, params):\n"
        "    if len(df) < 5:\n"
        "        return None\n"
        "    return None\n"
    )
    ok3, msg3 = validate_ai_python_strategy(good_py)
    assert ok3 is True, msg3

    # Daily budget enforcement
    cfg = get_or_create_research_config(db_session)
    cfg.daily_trial_budget = 2
    db_session.commit()

    db_session.add(
        FactoryRun(
            strategy_family="ai_lab:test",
            symbol="GOLD#",
            timeframe="M15",
            started_at_utc=now_utc(),
            finished_at_utc=now_utc(),
            data_version="test",
            code_version_git_sha="ai-strategy-lab",
            n_trials=2,
            total_trials_cumulative=2,
            status="COMPLETED",
        )
    )
    db_session.commit()

    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))
    out = ai_sched.run_single_cycle(db_session, force_execute=True)
    assert out["status"] == "BUDGET_EXHAUSTED"
    assert out["daily_trials_used"] >= 2
    assert out["daily_trial_budget"] == 2


# ==============================================================================
# FOLLOW-UP #2: 2-Year Real History & DataQualityReport Gate (0 Trials Consumed)
# ==============================================================================

def test_data_gate_skips_short_history_and_bad_quality_with_zero_trials(db_session):
    from datetime import timedelta
    from types import SimpleNamespace
    import pandas as pd

    cfg = get_or_create_research_config(db_session)
    cfg.daily_trial_budget = 50
    cfg.auto_test_proposals = True
    cfg.enabled_pairs_json = json.dumps(["GOLD#"])
    cfg.enabled_setups_json = json.dumps(["liquidity_sweep_fvg_v1"])
    cfg.timeframes_json = json.dumps(["M15"])
    cfg.llm_consecutive_failures = 0
    cfg.llm_backoff_until_utc = None
    db_session.commit()

    runs_before = db_session.query(FactoryRun).count()
    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))

    # Case A: Only 60 days of history (< 730 days / 2 years) -> INSUFFICIENT_HISTORY, 0 trials!
    short_df = generate_random_walk_ohlcv(n_bars=500, freq_min=15, seed=77, start_price=2600.0)
    with patch(
        "backend.app.strategy_factory.research_scheduler.load_real_3y_bars_for_factory",
        return_value=(short_df, {}, "test_short_cache"),
    ):
        out_short = ai_sched.run_single_cycle(db_session, force_execute=True)

    assert out_short["status"] == "INSUFFICIENT_HISTORY"
    assert out_short["trials_consumed"] == 0
    assert "730 days" in out_short["reason"] or "2 years" in out_short["reason"]
    assert db_session.query(FactoryRun).count() == runs_before
    logged = db_session.query(AIStrategyProposal).filter_by(id=out_short["proposal_id"]).first()
    assert logged is not None and logged.status == "INSUFFICIENT_HISTORY"

    # Case B: >= 2 years span (800 days) BUT failing DataQualityReport -> INSUFFICIENT_HISTORY, 0 trials!
    t0 = datetime(2024, 1, 2, 0, 0, tzinfo=timezone.utc)
    long_times = [t0 + timedelta(days=i * 2) for i in range(410)]  # 818 days span
    long_df = pd.DataFrame(
        {
            "time": long_times,
            "open": [2600.0] * 410,
            "high": [2605.0] * 410,
            "low": [2595.0] * 410,
            "close": [2602.0] * 410,
            "tick_volume": [100] * 410,
            "spread": [20] * 410,
        }
    )
    fake_bad_dq = SimpleNamespace(passed=False, issues=["DUPLICATE_TIMESTAMPS", "EXCESSIVE_GAP"])
    with patch(
        "backend.app.strategy_factory.research_scheduler.load_real_3y_bars_for_factory",
        return_value=(long_df, {}, "test_bad_dq_cache"),
    ), patch(
        "backend.app.strategy_factory.research_scheduler.generate_data_quality_report",
        return_value=fake_bad_dq,
    ):
        out_dq = ai_sched.run_single_cycle(db_session, force_execute=True)

    assert out_dq["status"] == "INSUFFICIENT_HISTORY"
    assert out_dq["trials_consumed"] == 0
    assert "DataQualityReport" in out_dq["reason"]
    assert db_session.query(FactoryRun).count() == runs_before


# ==============================================================================
# FOLLOW-UP #3: Rule Parsed matcher_json Preview, Confirmation Gate & Test-Rule Dry Run
# ==============================================================================

def test_operator_rule_preview_confirm_gate_and_test_rule_dry_run(db_session):
    client = _make_client(db_session)

    # Seed a past proposal matching EURUSD# + ASIA session so Test Rule can find it
    p_past = AIStrategyProposal(
        proposal_hash="e" * 64,
        symbol="EURUSD#",
        timeframe="M15",
        setup_type="session_breakout_v1",
        strategy_id="session_breakout_v1",
        spec_json=json.dumps(
            {
                "symbol": "EURUSD#",
                "signal_tf": "M15",
                "trigger_tf": "M15",
                "strategy_id": "session_breakout_v1",
                "strategy_params": {},
                "htf_filter": "H1",
                "session_window": "ASIA",
                "entry_rule": {"entry_type": "MARKET", "trigger_tf": "M15"},
                "sl_rule": {"sl_mode": "ATR_MULT", "atr_tf": "M15", "atr_mult": 1.5, "sl_buffer_atr": 0.2},
                "tp_rule": {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 70},
                "exit_profile": {"trail_mode": "HWM_TIERS", "be_trigger_r": 0.6, "be_offset_r": 0.05, "partial_pct_at_tp1": 70},
                "regime_filter": {"regime": "ANY"},
            }
        ),
        rationale="Past EURUSD Asia breakout",
        status="TESTED",
        operator_review_status="PENDING",
    )
    db_session.add(p_past)
    db_session.commit()
    db_session.refresh(p_past)

    # 1. Preview returns parsed matcher_json
    r_prev = client.post(
        "/api/ai-research/rules/preview",
        json={
            "rule_type": "DONT",
            "rule_text": "Avoid EURUSD# session_breakout during ASIA session",
            "scope_pair": "EURUSD#",
            "scope_setup": "session_breakout_v1",
            "scope_session": "ASIA",
        },
    )
    assert r_prev.status_code == 200
    parsed = r_prev.json()["parsed_matcher"]
    assert parsed["scope_pair"] == "EURUSD#"
    assert parsed["scope_session"] == "ASIA"

    # 2. Test Rule dry-run lists the past matching proposal
    r_test = client.post(
        "/api/ai-research/rules/test",
        json={
            "rule_type": "DONT",
            "rule_text": "Avoid EURUSD# session_breakout during ASIA session",
            "scope_pair": "EURUSD#",
            "scope_setup": "session_breakout_v1",
            "scope_session": "ASIA",
        },
    )
    assert r_test.status_code == 200
    t_body = r_test.json()
    assert t_body["blocked_count"] >= 1
    assert any(bp["proposal_id"] == p_past.id for bp in t_body["blocked_proposals"])

    # 3. Creating without confirmed=True keeps rule INACTIVE until explicitly confirmed
    r_draft = client.post(
        "/api/ai-research/rules",
        json={
            "rule_type": "DONT",
            "rule_text": "Avoid EURUSD# session_breakout during ASIA session",
            "scope_pair": "EURUSD#",
            "scope_setup": "session_breakout_v1",
            "scope_session": "ASIA",
        },
    )
    assert r_draft.status_code == 200
    assert r_draft.json()["rule"]["active"] is False
    assert r_draft.json()["rule"]["confirmed"] is False
    rid = r_draft.json()["rule"]["id"]

    # Confirm -> activates rule
    r_conf = client.post(f"/api/ai-research/rules/{rid}/confirm", json={"confirmed_by": "Tushar"})
    assert r_conf.status_code == 200
    assert r_conf.json()["rule"]["active"] is True
    assert r_conf.json()["rule"]["confirmed"] is True


# ==============================================================================
# FOLLOW-UP #4: LLM Robustness, Backoff (0 Trials, No Tight Loop), Config Models & Daily Cost
# ==============================================================================

def test_llm_failure_timeout_invalid_json_backs_off_zero_trials_and_logs_usage(db_session):
    from types import SimpleNamespace
    import time as _time
    from backend.app.core.config import settings
    from backend.app.ai_brain.usage_tracker import get_daily_llm_usage

    cfg = get_or_create_research_config(db_session)
    cfg.daily_trial_budget = 50
    cfg.auto_test_proposals = False
    cfg.enabled_pairs_json = json.dumps(["GOLD#"])
    cfg.enabled_setups_json = json.dumps(["liquidity_sweep_fvg_v1"])
    cfg.timeframes_json = json.dumps(["M15"])
    cfg.llm_consecutive_failures = 0
    cfg.llm_backoff_until_utc = None
    db_session.commit()

    calls = {"n": 0, "models": []}

    class BadJsonClient:
        class models:
            @staticmethod
            def generate_content(model, contents, config=None):
                calls["n"] += 1
                calls["models"].append(model)
                return SimpleNamespace(
                    text="{invalid json not closed",
                    usage_metadata=SimpleNamespace(
                        prompt_token_count=120,
                        candidates_token_count=30,
                        thoughts_token_count=0,
                        cached_content_token_count=0,
                        total_token_count=150,
                    ),
                )

    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=True, timeout_sec=1.5))
    runs_before = db_session.query(FactoryRun).count()

    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(True, None, {"span_days": 800.0}, "mock_cache", None),
    ), patch(
        "backend.app.ai_brain.gemini_supervisor.gemini_supervisor.get_client",
        return_value=(BadJsonClient(), settings.LLM_REASONING_MODEL),
    ):
        # 1. Invalid JSON -> logged as LLM_ERROR, 0 trials, exponential backoff set
        out1 = ai_sched.run_single_cycle(db_session, force_execute=False)
        assert out1["status"] == "LLM_ERROR"
        assert out1["code"] == "LLM_INVALID_JSON"
        assert out1["trials_consumed"] == 0
        assert out1["backoff_seconds"] == 60
        assert calls["n"] == 1
        assert calls["models"][0] == settings.LLM_REASONING_MODEL
        assert db_session.query(FactoryRun).count() == runs_before

        # 2. Immediate retry MUST back off without calling LLM again (no tight loop!)
        out2 = ai_sched.run_single_cycle(db_session, force_execute=False)
        assert out2["status"] == "LLM_BACKOFF"
        assert out2["trials_consumed"] == 0
        assert calls["n"] == 1  # Still 1: LLM was NOT called during backoff!

    # 3. Verify tokens & cost were logged today + both configured models exposed
    usage = get_daily_llm_usage(db_session)
    assert usage["calls"] >= 1
    assert usage["total_tokens"] >= 150
    assert usage["llm_fast_model"] == settings.LLM_FAST_MODEL
    assert usage["llm_reasoning_model"] == settings.LLM_REASONING_MODEL

    # 4. Simulate timeout after backoff expires -> exponential backoff increases to 120s
    cfg.llm_backoff_until_utc = None
    db_session.commit()

    class SlowClient:
        class models:
            @staticmethod
            def generate_content(model, contents, config=None):
                _time.sleep(2.5)
                return SimpleNamespace(text="{}")

    ai_sched_fast_to = AIResearchScheduler(generator=StrategyGenerator(use_llm=True, timeout_sec=0.3))
    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(True, None, {"span_days": 800.0}, "mock_cache", None),
    ), patch(
        "backend.app.ai_brain.gemini_supervisor.gemini_supervisor.get_client",
        return_value=(SlowClient(), settings.LLM_REASONING_MODEL),
    ):
        out_to = ai_sched_fast_to.run_single_cycle(db_session, force_execute=False)
    assert out_to["status"] == "LLM_ERROR"
    assert out_to["code"] == "LLM_TIMEOUT"
    assert out_to["trials_consumed"] == 0
    assert out_to["backoff_seconds"] == 120  # 2nd consecutive failure -> 60 * 2^1 = 120s


# ==============================================================================
# FOLLOW-UP #5: Once-Daily Telegram Digest (Tested, Passed, Rejected+Why, Review Queue)
# ==============================================================================

@pytest.mark.asyncio
async def test_daily_telegram_digest_content_and_once_per_day_idempotency(db_session):
    from unittest.mock import AsyncMock
    from backend.app.strategy_factory.research_scheduler import send_daily_research_digest

    cfg = get_or_create_research_config(db_session)
    cfg.last_digest_sent_date_utc = None
    db_session.commit()

    # Ensure at least one pending review proposal exists today
    db_session.add(
        AIStrategyProposal(
            proposal_hash="f" * 64,
            symbol="GOLD#",
            timeframe="M15",
            setup_type="liquidity_sweep_fvg_v1",
            strategy_id="liquidity_sweep_fvg_v1",
            spec_json='{"symbol":"GOLD#"}',
            rationale="Awaiting operator review",
            status="PROPOSED",
            operator_review_status="PENDING",
            created_at_utc=now_utc(),
        )
    )
    db_session.commit()

    mock_notify = AsyncMock(return_value=True)
    with patch(
        "backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_daily_research_digest",
        new=mock_notify,
    ):
        res1 = await send_daily_research_digest(db_session, force=False)
        assert res1["sent"] is True
        assert mock_notify.await_count == 1
        html_sent = res1["digest"]["html_message"]
        assert "AI STRATEGY LAB" in html_sent
        assert "Waiting in Review Queue" in html_sent
        assert "LLM Usage Today" in html_sent

        # Second call same UTC day MUST be skipped (strictly 1 Telegram message per day)
        res2 = await send_daily_research_digest(db_session, force=False)
        assert res2["sent"] is False
        assert res2["skipped_reason"] == "ALREADY_SENT_TODAY"
        assert mock_notify.await_count == 1


# ==============================================================================
# PRE-PHASE-7 CHECKS: Data Gate Before Review Queue, Asset-Class Filter, Source Tag
# ==============================================================================

def test_data_gate_blocks_review_queue_and_asset_class_filter_blocks_crypto_on_gold(db_session):
    from backend.app.strategy_factory.research_scheduler import mark_blocked_no_data_proposals
    from backend.app.strategy_factory.strategy_generator import (
        is_setup_compatible_with_symbol,
        infer_symbol_asset_class,
    )

    # 1. Asset-class setup compatibility
    assert infer_symbol_asset_class("GOLD#") == "COMMODITIES"
    assert infer_symbol_asset_class("EURUSD#") == "FOREX"
    assert infer_symbol_asset_class("BTCUSD#") == "CRYPTO"

    assert is_setup_compatible_with_symbol("GOLD#", "crypto_volatility_squeeze_v1", allow_cross_asset=False) is False
    assert is_setup_compatible_with_symbol("EURUSD#", "crypto_volatility_squeeze_v1", allow_cross_asset=False) is False
    assert is_setup_compatible_with_symbol("BTCUSD#", "crypto_volatility_squeeze_v1", allow_cross_asset=False) is True
    assert is_setup_compatible_with_symbol("GOLD#", "crypto_volatility_squeeze_v1", allow_cross_asset=True) is True

    # 2. Data gate blocks BEFORE review queue even when auto_test_proposals=False / force_execute=False
    cfg = get_or_create_research_config(db_session)
    cfg.daily_trial_budget = 50
    cfg.auto_test_proposals = False
    cfg.allow_cross_asset_setups = False
    cfg.enabled_pairs_json = json.dumps(["GOLD#"])
    cfg.enabled_setups_json = json.dumps(["liquidity_sweep_fvg_v1"])
    cfg.timeframes_json = json.dumps(["M15"])
    db_session.commit()

    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))
    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(False, None, {}, "mock_cache", "INSUFFICIENT_HISTORY: GOLD# M15 has 0 days (< 730 days)"),
    ):
        out = ai_sched.run_single_cycle(db_session, force_execute=False)

    assert out["status"] == "INSUFFICIENT_HISTORY"
    assert out["trials_consumed"] == 0
    prop = db_session.query(AIStrategyProposal).filter_by(id=out["proposal_id"]).first()
    assert prop is not None
    assert prop.operator_review_status == "BLOCKED_NO_DATA"

    # 3. mark_blocked_no_data_proposals marks existing stale PENDING proposals as BLOCKED_NO_DATA
    stale = AIStrategyProposal(
        proposal_hash="9" * 64,
        symbol="GOLD#",
        timeframe="M15",
        setup_type="session_breakout_v1",
        strategy_id="session_breakout_v1",
        spec_json='{"symbol":"GOLD#","signal_tf":"M15","strategy_id":"session_breakout_v1"}',
        rationale="Old template before data gate",
        created_by="TEMPLATE",
        status="PROPOSED",
        operator_review_status="PENDING",
    )
    db_session.add(stale)
    db_session.commit()
    db_session.refresh(stale)

    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(False, None, {}, "mock_cache", "INSUFFICIENT_HISTORY: GOLD# M15 missing"),
    ):
        marked_ids = mark_blocked_no_data_proposals(db_session)

    assert stale.id in marked_ids
    db_session.refresh(stale)
    assert stale.operator_review_status == "BLOCKED_NO_DATA"
    assert stale.status == "BLOCKED_NO_DATA"

    # 4. Template fallback is explicitly labeled source=TEMPLATE via API
    client = _make_client(db_session)
    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(True, None, {"span_days": 900.0}, "mock_cache", None),
    ):
        tpl_out = ai_sched.run_single_cycle(db_session, cycle_mode="TUNE", force_execute=False)
    assert tpl_out["status"] == "QUEUED_FOR_REVIEW"
    resp = client.get("/api/ai-research/proposals")
    assert resp.status_code == 200
    rows = resp.json()["items"]
    matched = [r for r in rows if r["id"] == tpl_out["proposal_id"]]
    assert matched and matched[0]["source"] == "TEMPLATE"


# ==============================================================================
# FOLLOW-UPS: Single-Flight Lock, D1 Gate, llm_model Pass Rate & Sunday Backfill
# ==============================================================================

def test_single_flight_db_lock_blocks_concurrent_trials_and_reclaims_stale_after_30min(db_session):
    from datetime import timedelta
    from backend.app.strategy_factory.research_scheduler import (
        RESEARCH_LOCK_STALE_SEC,
        acquire_research_lock,
        get_research_lock_status,
        release_research_lock,
    )

    assert RESEARCH_LOCK_STALE_SEC == 1800  # 30 minutes
    cfg = get_or_create_research_config(db_session)
    cfg.active_lock_owner = None
    cfg.active_lock_acquired_at_utc = None
    cfg.enabled_pairs_json = json.dumps(["GOLD#"])
    cfg.enabled_setups_json = json.dumps(["liquidity_sweep_fvg_v1"])
    cfg.timeframes_json = json.dumps(["H1"])
    db_session.commit()

    # 1. Acquire lock to simulate an in-flight trial
    ok1, holder_token, meta1 = acquire_research_lock(db_session, owner_token="active_worker_1")
    assert ok1 is True and meta1["acquired"] is True
    assert get_research_lock_status(db_session)["locked"] is True

    # 2. A concurrent run_single_cycle MUST immediately return LOCKED_IN_PROGRESS with 0 trials!
    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))
    out_locked = ai_sched.run_single_cycle(db_session, force_execute=False)
    assert out_locked["status"] == "LOCKED_IN_PROGRESS"
    assert out_locked["trials_consumed"] == 0
    assert out_locked["lock"]["holder"] == "active_worker_1"

    # 3. Age the lock to 31 minutes (> 30 min stale threshold) + seed an orphaned RUNNING proposal
    stale_time = now_utc() - timedelta(minutes=31)
    cfg = get_or_create_research_config(db_session)
    cfg.active_lock_acquired_at_utc = stale_time
    orphan = AIStrategyProposal(
        proposal_hash="8" * 64,
        symbol="GOLD#",
        timeframe="H1",
        setup_type="liquidity_sweep_fvg_v1",
        strategy_id="liquidity_sweep_fvg_v1",
        spec_json='{"symbol":"GOLD#","signal_tf":"H1"}',
        rationale="Crashed worker orphan",
        status="RUNNING",
        operator_review_status="PENDING",
        created_by="LLM",
        llm_model="gemini-3.6-flash",
        created_at_utc=stale_time,
        updated_at_utc=stale_time,
    )
    db_session.add(orphan)
    db_session.commit()
    db_session.refresh(orphan)

    assert get_research_lock_status(db_session)["is_stale"] is True

    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(True, None, {}, "mock_cache", "OK"),
    ):
        out_reclaimed = ai_sched.run_single_cycle(db_session, force_execute=False)

    assert out_reclaimed["status"] != "LOCKED_IN_PROGRESS"
    # Lock MUST be released after cycle finishes
    assert get_research_lock_status(db_session)["locked"] is False
    # Orphaned RUNNING proposal older than 30m MUST be marked FAILED
    db_session.refresh(orphan)
    assert orphan.status == "FAILED"
    assert "STALE_LOCK_RECLAIMED" in (orphan.filter_reason or "")
    release_research_lock(db_session, holder_token)


def test_d1_excluded_until_data_readiness_passes_and_llm_model_pass_rates_tracked(db_session):
    from backend.app.strategy_factory.research_scheduler import _pick_ready_timeframe
    from backend.app.strategy_factory.strategy_generator import compute_model_pass_rates

    # 1. D1 excluded when check_real_data_readiness('GOLD#', 'D1') fails; included once it passes
    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(False, None, {}, "NO_DATA", "INSUFFICIENT_HISTORY"),
    ):
        assert _pick_ready_timeframe("GOLD#", ["D1", "H1"], 0) == "H1"
        assert _pick_ready_timeframe("GOLD#", ["D1", "M15", "H1"], 0) == "M15"

    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(True, None, {}, "parquet_bar_store", "OK"),
    ):
        assert _pick_ready_timeframe("GOLD#", ["D1", "H1"], 0) == "D1"

    # 2. Seed proposals with distinct llm_model values and verify per-model pass rate aggregation
    c_pass = _seed_factory_combination(
        db_session,
        combo_hash="7" * 64,
        symbol="GOLD#",
        strategy_id="liquidity_sweep_fvg_v1",
        status="BACKTEST_PASSED",
        trades=140,
        pf=1.9,
    )
    c_fail = _seed_factory_combination(
        db_session,
        combo_hash="6" * 64,
        symbol="EURUSD#",
        strategy_id="ema_pullback_v1",
        status="REJECTED",
        trades=110,
        pf=0.7,
    )
    db_session.add_all(
        [
            AIStrategyProposal(
                proposal_hash="7" * 64,
                symbol="GOLD#",
                timeframe="H1",
                setup_type="liquidity_sweep_fvg_v1",
                strategy_id="liquidity_sweep_fvg_v1",
                spec_json='{"symbol":"GOLD#","signal_tf":"H1"}',
                rationale="Passed LLM proposal",
                status="TESTED",
                operator_review_status="PENDING",
                combination_id=c_pass.id,
                created_by="LLM",
                llm_model="gemini-3.6-flash",
            ),
            AIStrategyProposal(
                proposal_hash="6" * 64,
                symbol="EURUSD#",
                timeframe="H1",
                setup_type="ema_pullback_v1",
                strategy_id="ema_pullback_v1",
                spec_json='{"symbol":"EURUSD#","signal_tf":"H1"}',
                rationale="Rejected LLM proposal",
                status="TESTED",
                operator_review_status="PENDING",
                combination_id=c_fail.id,
                created_by="LLM",
                llm_model="gemini-3.6-flash",
            ),
        ]
    )
    db_session.commit()

    stats = compute_model_pass_rates(db_session)
    g36 = next((s for s in stats if s["llm_model"] == "gemini-3.6-flash"), None)
    assert g36 is not None
    assert g36["tested_count"] >= 2
    assert g36["passed_count"] >= 1
    assert 0.0 < g36["pass_rate_pct"] <= 100.0

    client = _make_client(db_session)
    st_resp = client.get("/api/ai-research/status")
    assert st_resp.status_code == 200
    body = st_resp.json()
    assert "model_stats" in body and any(m["llm_model"] == "gemini-3.6-flash" for m in body["model_stats"])
    assert "single_flight_lock" in body


@pytest.mark.asyncio
async def test_weekly_sunday_auto_backfill_blocks_pair_on_dq_failure_and_unblocks_on_pass(db_session):
    from unittest.mock import AsyncMock
    from backend.app.strategy_factory.research_scheduler import (
        get_dq_blocked_pairs,
        run_weekly_sunday_backfill,
    )

    cfg = get_or_create_research_config(db_session)
    cfg.enabled_pairs_json = json.dumps(["GOLD#"])
    cfg.enabled_setups_json = json.dumps(["liquidity_sweep_fvg_v1"])
    cfg.timeframes_json = json.dumps(["H1"])
    cfg.last_weekly_backfill_date_utc = None
    cfg.dq_blocked_pairs_json = "{}"
    db_session.commit()

    # 1. Non-Sunday (Monday 2026-12-14) MUST skip when force=False
    monday = datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)
    res_mon = await run_weekly_sunday_backfill(db_session, force=False, now_dt=monday)
    assert res_mon["ran"] is False
    assert res_mon["skipped_reason"] == "NOT_SUNDAY"

    # 2. Sunday (2026-12-13) with failing DataQualityReport -> blocks GOLD# + alerts Telegram
    sunday = datetime(2026, 12, 13, 3, 0, tzinfo=timezone.utc)
    mock_bf_fail = AsyncMock(
        return_value={
            "symbol": "GOLD#",
            "timeframes": {
                "M15": {
                    "bars_stored": 70000,
                    "coverage_days": 1095.0,
                    "quality_passed": False,
                    "quality_report": {"issues": ["Detected 2 abnormal gaps on M15"]},
                },
                "H1": {"bars_stored": 17000, "coverage_days": 1095.0, "quality_passed": True},
            },
        }
    )
    mock_tg = AsyncMock(return_value=True)
    with patch(
        "backend.app.strategy_factory.research_scheduler.parquet_bar_store.backfill_from_mt5",
        new=mock_bf_fail,
    ), patch(
        "backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_system_guardrail",
        new=mock_tg,
    ):
        res_sun = await run_weekly_sunday_backfill(db_session, force=False, now_dt=sunday)

    assert res_sun["ran"] is True
    assert "GOLD#" in res_sun["newly_blocked"]
    assert "GOLD#" in get_dq_blocked_pairs(get_or_create_research_config(db_session))
    assert mock_tg.await_count == 1

    # 3. Same Sunday second call is idempotent (skipped)
    res_sun2 = await run_weekly_sunday_backfill(db_session, force=False, now_dt=sunday)
    assert res_sun2["ran"] is False
    assert res_sun2["skipped_reason"] == "ALREADY_RAN_THIS_SUNDAY"

    # 4. Research cycle MUST block GOLD# with DQ_BLOCKED and 0 trials consumed!
    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))
    out_blk = ai_sched.run_single_cycle(db_session, force_execute=False)
    assert out_blk["status"] == "DQ_BLOCKED"
    assert out_blk["trials_consumed"] == 0

    # 5. Subsequent clean backfill passing DQ unblocks GOLD#
    mock_bf_pass = AsyncMock(
        return_value={
            "symbol": "GOLD#",
            "timeframes": {
                "M15": {"bars_stored": 70800, "coverage_days": 1096.0, "quality_passed": True},
                "H1": {"bars_stored": 17700, "coverage_days": 1096.0, "quality_passed": True},
            },
        }
    )
    with patch(
        "backend.app.strategy_factory.research_scheduler.parquet_bar_store.backfill_from_mt5",
        new=mock_bf_pass,
    ):
        res_clean = await run_weekly_sunday_backfill(db_session, force=True, now_dt=sunday)

    assert "GOLD#" in res_clean["unblocked"]
    assert "GOLD#" not in get_dq_blocked_pairs(get_or_create_research_config(db_session))



