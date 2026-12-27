"""QA Regression & End-to-End Tests for Strategy Lab Fixes (2026-12-15).

Covers:
1. Test Rule dry-run & rule creation honor auto-parsed `scope_pair` / `scope_session` (zero cross-pair false matches).
2. Same-window metric consistency (`trades`, `profit_factor`, `expectancy_r`, `metrics_window`) across
   Heatmap, Setups, and Proposals (eliminates IS-trades + WF_OOS-PF mixing & `0t PF 1.25` bug).
3. `GET /api/ai-brain/wait-reasons` & `GET /api/ai/wait-reasons` return HTTP 200 with gate breakdown (fixes 404).
4. Python Strategy Sandbox API full cycle: validate (valid + invalid AST), save, update, delete, restore, backtest.
5. End-to-end flow: propose -> validate DSL -> Phase 4 factory (IS/WF/holdout lock) -> SHADOW signal on live radar
   -> SHADOW->DEMO promotion -> DEMO dispatch strictly through GateChain + RiskGovernor -> LIVE requires manual approval.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pandas as pd
import pytest
from sqlalchemy.orm import sessionmaker

from backend.app.ai_brain.scheduler import LiveIntervalScheduler
from backend.app.api.routes.ai_brain import brain_router, router as ai_router
from backend.app.api.routes.ai_research import router as ai_research_router
from backend.app.api.routes.factory import router as factory_router
from backend.app.api.routes.strategies import router as strategies_router
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import (
    AIInventedSetup,
    AIStrategyProposal,
    AppSettings,
    Combination,
    CombinationLifecycle,
    CombinationShadowSignal,
    FactoryBacktestResult,
    FactoryRun,
    GeminiAnalysisReport,
    OperatorRule,
    StrategyScript,
    TradeLedger,
    TradingPairBot,
)
from backend.app.db.session import get_db
from backend.app.strategy_factory.data_vault import HoldoutVault
from backend.app.strategy_factory.factory import FactoryValidationConfig
from backend.app.strategy_factory.promotion_manager import (
    ManualApprovalRequiredError,
    promotion_manager,
)
from backend.app.strategy_factory.research_scheduler import AIResearchScheduler, get_or_create_research_config
from backend.app.strategy_factory.setup_dsl import normalize_dsl_setup
from backend.app.strategy_factory.strategy_generator import StrategyGenerator, build_pair_setup_heatmap
from backend.tests.synthetic_generators import generate_random_walk_ohlcv


def _make_client(db_session):
    app = FastAPI()
    app.include_router(ai_router, prefix="/api")
    app.include_router(brain_router, prefix="/api")
    app.include_router(ai_research_router, prefix="/api")
    app.include_router(factory_router, prefix="/api")
    app.include_router(strategies_router, prefix="/api")

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_rule_dry_run_and_create_honor_auto_parsed_pair_scope(db_session):
    """Test Rule with dropdown scope_pair=ALL MUST filter strictly to GOLD# when text mentions GOLD#."""
    p_gold = AIStrategyProposal(
        proposal_hash="qa_gold_asia_" + "1" * 51,
        symbol="GOLD#",
        timeframe="M15",
        setup_type="session_breakout_v1",
        strategy_id="session_breakout_v1",
        spec_json=json.dumps({"symbol": "GOLD#", "signal_tf": "M15", "strategy_id": "session_breakout_v1", "session_window": "ASIA"}),
        rationale="Gold Asia breakout",
        status="TESTED",
        operator_review_status="AUTO_EXPIRED",
    )
    p_eur = AIStrategyProposal(
        proposal_hash="qa_eur_asia_" + "2" * 52,
        symbol="EURUSD#",
        timeframe="M15",
        setup_type="session_breakout_v1",
        strategy_id="session_breakout_v1",
        spec_json=json.dumps({"symbol": "EURUSD#", "signal_tf": "M15", "strategy_id": "session_breakout_v1", "session_window": "ASIA"}),
        rationale="EURUSD Asia breakout",
        status="TESTED",
        operator_review_status="AUTO_EXPIRED",
    )
    p_gbp = AIStrategyProposal(
        proposal_hash="qa_gbp_asia_" + "3" * 52,
        symbol="GBPUSD#",
        timeframe="M15",
        setup_type="session_breakout_v1",
        strategy_id="session_breakout_v1",
        spec_json=json.dumps({"symbol": "GBPUSD#", "signal_tf": "M15", "strategy_id": "session_breakout_v1", "session_window": "ASIA"}),
        rationale="GBPUSD Asia breakout",
        status="TESTED",
        operator_review_status="AUTO_EXPIRED",
    )
    db_session.add_all([p_gold, p_eur, p_gbp])
    db_session.commit()

    client = _make_client(db_session)
    res = client.post(
        "/api/ai-research/rules/test",
        json={
            "rule_text": "Don't trade GOLD# breakouts during ASIA session",
            "rule_type": "DONT",
            "scope_pair": "ALL",
            "scope_setup": "ALL",
            "scope_session": "ALL",
            "limit": 200,
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["parsed_matcher"]["scope_pair"] == "GOLD#"
    blocked_ids = {b["proposal_id"] for b in body["blocked_proposals"]}
    blocked_syms = {b["symbol"] for b in body["blocked_proposals"]}
    assert p_gold.id in blocked_ids
    assert p_eur.id not in blocked_ids
    assert p_gbp.id not in blocked_ids
    assert blocked_syms <= {"GOLD#"}

    # Creating the rule with scope_pair="ALL" persists effective scope_pair="GOLD#"
    cr = client.post(
        "/api/ai-research/rules",
        json={
            "rule_text": "Don't trade GOLD# breakouts during ASIA session",
            "rule_type": "DONT",
            "scope_pair": "ALL",
            "scope_setup": "ALL",
            "scope_session": "ALL",
            "confirmed": False,
        },
    )
    assert cr.status_code == 200
    created_id = cr.json()["rule"]["id"]
    assert cr.json()["rule"]["scope_pair"] == "GOLD#"

    # Clean up test rows
    db_session.query(OperatorRule).filter_by(id=created_id).delete(synchronize_session=False)
    for p in (p_gold, p_eur, p_gbp):
        db_session.delete(p)
    db_session.commit()


def test_same_window_metrics_across_heatmap_setups_and_proposals(db_session):
    """Trades, PF and expectancy MUST come from the SAME window on Heatmap, Setups, and Proposals."""
    run = FactoryRun(
        started_at_utc=now_utc(),
        finished_at_utc=now_utc(),
        strategy_family="ai_lab:qa_window_test",
        code_version_git_sha="ai-strategy-lab",
        n_trials=2,
        total_trials_cumulative=2,
        status="COMPLETED",
    )
    db_session.add(run)
    db_session.flush()

    # Case A: Combo with IS=644t (PF 0.90, -0.05R) and WF_OOS=142t (PF 1.35, +0.18R)
    c_oil = Combination(
        combo_hash="qa_win_oil_" + "a" * 53,
        strategy_id="ema_pullback_v1",
        params_json="{}",
        symbol="OILCASH#",
        signal_tf="H1",
        trigger_tf="H1",
        htf_filter="H4",
        session_window="ALL",
    )
    # Case B: DSL Setup with IS=0t and WF_OOS=70t (PF 1.2512, +0.099R) — exact regression for SILVER bug
    dsl_res = normalize_dsl_setup(
        {
            "name": "QA_SILVER_Window_Consistency",
            "symbol": "SILVER#",
            "signal_tf": "H1",
            "htf_filter": "NONE",
            "session_window": "ALL",
            "mode": "SWING",
            "entry_type": "MARKET",
            "entry_trigger": {"kind": "RANGE_BREAKOUT", "lookback": 12, "close_confirm": True},
            "filters": [],
            "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.6, "sl_buffer_atr": 0.1},
            "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 50},
            "exit_profile": {"trail_mode": "HWM_TIERS", "be_trigger_r": 1.0, "be_offset_r": 0.1},
        }
    )
    assert dsl_res.ok and dsl_res.spec is not None
    fid = f"ai_dsl_{dsl_res.logic_hash[:10]}"
    inv = db_session.query(AIInventedSetup).filter_by(family_id=fid).first()
    created_inv = False
    if inv is None:
        inv = AIInventedSetup(
            family_id=fid,
            logic_hash=dsl_res.logic_hash,
            name=dsl_res.spec.name,
            symbol_scope="SILVER#",
            dsl_json=json.dumps(dsl_res.spec.model_dump()),
            plain_english_logic="Range 12-bar breakout",
            rationale="Window consistency check",
            status="ACTIVE",
            source="LLM_NEW_SETUP",
            llm_model="gemini-3.6-flash",
            created_at_utc=now_utc(),
            updated_at_utc=now_utc(),
        )
        db_session.add(inv)
        created_inv = True
        db_session.flush()

    c_sil = Combination(
        combo_hash="qa_win_sil_" + "b" * 53,
        strategy_id=fid,
        params_json="{}",
        symbol="SILVER#",
        signal_tf="H1",
        trigger_tf="H1",
        htf_filter="NONE",
        session_window="ALL",
    )
    db_session.add_all([c_oil, c_sil])
    db_session.flush()

    db_session.add_all(
        [
            CombinationLifecycle(combination_id=c_oil.id, status="BACKTEST_PASSED"),
            CombinationLifecycle(combination_id=c_sil.id, status="INSUFFICIENT_DATA"),
            FactoryBacktestResult(
                run_id=run.id, combination_id=c_oil.id, window_type="IS",
                trades=644, win_rate=Decimal("0.42"), profit_factor=Decimal("0.90"),
                expectancy_r=Decimal("-0.05"), max_dd_r=Decimal("12.0"), sharpe=Decimal("-0.1"),
                deflated_sharpe=Decimal("0.1"), fdr_q=Decimal("0.5"), score=Decimal("-0.2"),
                passed=False, fail_reasons_json="[]",
            ),
            FactoryBacktestResult(
                run_id=run.id, combination_id=c_oil.id, window_type="WF_OOS",
                trades=142, win_rate=Decimal("0.55"), profit_factor=Decimal("1.35"),
                expectancy_r=Decimal("0.18"), max_dd_r=Decimal("5.0"), sharpe=Decimal("1.1"),
                deflated_sharpe=Decimal("0.8"), fdr_q=Decimal("0.04"), score=Decimal("1.2"),
                passed=True, fail_reasons_json="[]",
            ),
            FactoryBacktestResult(
                run_id=run.id, combination_id=c_sil.id, window_type="IS",
                trades=0, win_rate=Decimal("0.0"), profit_factor=Decimal("0.0"),
                expectancy_r=Decimal("0.0"), max_dd_r=Decimal("0.0"), sharpe=Decimal("0.0"),
                deflated_sharpe=Decimal("0.0"), fdr_q=Decimal("1.0"), score=Decimal("-999.0"),
                passed=False, fail_reasons_json=json.dumps(["INSUFFICIENT_IS_TRADES"]),
            ),
            FactoryBacktestResult(
                run_id=run.id, combination_id=c_sil.id, window_type="WF_OOS",
                trades=70, win_rate=Decimal("0.50"), profit_factor=Decimal("1.2512"),
                expectancy_r=Decimal("0.099"), max_dd_r=Decimal("4.2"), sharpe=Decimal("0.6"),
                deflated_sharpe=Decimal("0.2"), fdr_q=Decimal("0.8"), score=Decimal("-999.0"),
                passed=False, fail_reasons_json=json.dumps(["INSUFFICIENT_IS_TRADES"]),
            ),
        ]
    )
    p_oil = AIStrategyProposal(
        proposal_hash="qa_prop_oil_" + "c" * 52,
        symbol="OILCASH#",
        timeframe="H1",
        setup_type="ema_pullback_v1",
        strategy_id="ema_pullback_v1",
        spec_json=json.dumps({"symbol": "OILCASH#", "signal_tf": "H1", "strategy_id": "ema_pullback_v1"}),
        rationale="Oil window test",
        status="TESTED",
        operator_review_status="PENDING",
        combination_id=c_oil.id,
    )
    db_session.add(p_oil)
    db_session.commit()

    # 1. Heatmap: OILCASH# trades MUST be 142 (WF_OOS), NOT 644 (IS)!
    hm = build_pair_setup_heatmap(db_session, pairs=["OILCASH#"], setups=["ema_pullback_v1"])
    assert len(hm) == 1
    assert hm[0]["metrics_window"] == "WF_OOS"
    assert hm[0]["best_trades"] == 142
    assert hm[0]["best_is_trades"] == 644
    assert hm[0]["best_oos_trades"] == 142
    assert hm[0]["best_profit_factor"] == pytest.approx(1.35, abs=1e-3)
    assert hm[0]["best_expectancy_r"] == pytest.approx(0.18, abs=1e-3)

    client = _make_client(db_session)
    # 2. Setups: SILVER# MUST show 70 OOS trades (matching PF 1.2512 & +0.099R), never 0t!
    s_res = client.get("/api/ai-research/setups")
    assert s_res.status_code == 200
    s_item = next(x for x in s_res.json()["items"] if x["family_id"] == fid)
    sil_stat = next(ps for ps in s_item["per_pair_stats"] if ps["symbol"] == "SILVER#")
    assert sil_stat["metrics_window"] == "WF_OOS"
    assert sil_stat["trades"] == 70
    assert sil_stat["is_trades"] == 0
    assert sil_stat["oos_trades"] == 70
    assert sil_stat["profit_factor"] == pytest.approx(1.2512, abs=1e-3)
    assert sil_stat["expectancy_r"] == pytest.approx(0.099, abs=1e-3)

    # 3. Proposals: OILCASH# metrics all come from WF_OOS
    pr_res = client.get("/api/ai-research/proposals?limit=50")
    assert pr_res.status_code == 200
    pr_item = next(x for x in pr_res.json()["items"] if x["id"] == p_oil.id)
    assert pr_item["metrics"]["metrics_window"] == "WF_OOS"
    assert pr_item["metrics"]["trades"] == 142
    assert pr_item["metrics"]["is_trades"] == 644
    assert pr_item["metrics"]["oos_trades"] == 142

    # Cleanup
    db_session.delete(p_oil)
    db_session.query(FactoryBacktestResult).filter(FactoryBacktestResult.combination_id.in_([c_oil.id, c_sil.id])).delete(synchronize_session=False)
    db_session.query(CombinationLifecycle).filter(CombinationLifecycle.combination_id.in_([c_oil.id, c_sil.id])).delete(synchronize_session=False)
    db_session.delete(c_oil)
    db_session.delete(c_sil)
    if created_inv:
        db_session.delete(inv)
    db_session.delete(run)
    db_session.commit()


def test_wait_reasons_endpoint_returns_200_with_gate_breakdown(db_session):
    """GET /api/ai-brain/wait-reasons and /api/ai/wait-reasons return 200 with accurate gate counts (fixes 404)."""
    now = now_utc()
    r1 = GeminiAnalysisReport(
        account_type="DEMO", symbol="GOLD#", market_regime="RANGE_SWEEP", decision="WAIT", execution_status="WAITING",
        thesis_text="Counter-trend rejected",
        wait_gate="GATE_1_TREND", wait_gate_reason="H4 bearish vs M15 long",
        scanned_at_utc=now - timedelta(minutes=10),
    )
    r2 = GeminiAnalysisReport(
        account_type="DEMO", symbol="EURUSD#", market_regime="RANGE_SWEEP", decision="WAIT", execution_status="WAITING",
        thesis_text="HTF conflict",
        wait_gate="GATE_1_TREND", wait_gate_reason="HTF conflict",
        scanned_at_utc=now - timedelta(minutes=5),
    )
    r3 = GeminiAnalysisReport(
        account_type="DEMO", symbol="GOLD#", market_regime="TRENDING_UP", decision="WAIT", execution_status="WAITING",
        thesis_text="No clean trigger",
        wait_gate="ALL_PASS", wait_gate_reason="Chose WAIT",
        scanned_at_utc=now - timedelta(minutes=2),
    )
    r4 = GeminiAnalysisReport(
        account_type="DEMO", symbol="GOLD#", market_regime="TRENDING_UP", decision="EXECUTE_SCALP", execution_status="EXECUTED",
        thesis_text="Executed", raw_snapshot_json="{}", scanned_at_utc=now - timedelta(minutes=1),
    )
    db_session.add_all([r1, r2, r3, r4])
    db_session.commit()

    client = _make_client(db_session)
    for path in ("/api/ai-brain/wait-reasons?hours=24", "/api/ai/wait-reasons?hours=24"):
        resp = client.get(path)
        assert resp.status_code == 200
        body = resp.json()
        assert body["hours"] == 24
        assert body["total_non_execute_scans"] >= 3
        gates = {g["gate"]: g for g in body["by_gate"]}
        assert gates["GATE_1_TREND"]["count"] >= 2
        assert "ALL_PASS" in gates

    for r in (r1, r2, r3, r4):
        db_session.delete(r)
    db_session.commit()


def test_sandbox_ast_validate_save_delete_restore_and_backtest_api(db_session):
    """Exercise Python Strategy Sandbox API end-to-end on xm_trading_v2_test."""
    client = _make_client(db_session)

    good_code = (
        "def evaluate(df, params):\n"
        "    if len(df) < 20:\n"
        "        return None\n"
        "    c = float(df['close'].iloc[-1])\n"
        "    prev_hi = float(df['high'].iloc[-10:-1].max())\n"
        "    if c > prev_hi:\n"
        "        return {'signal': 'BUY', 'sl': c - 5.0, 'tp1': c + 7.5, 'tp2': c + 12.5, 'reason': 'breakout'}\n"
        "    return None\n"
    )
    bad_code = "import os\ndef evaluate(df, params):\n    return None\n"

    # 1. Validate AST (valid + invalid)
    r_ok = client.post("/api/strategies/validate", json={"python_code": good_code})
    assert r_ok.status_code == 200 and r_ok.json()["valid"] is True

    r_bad = client.post("/api/strategies/validate", json={"python_code": bad_code})
    assert r_bad.status_code == 200 and r_bad.json()["valid"] is False

    # 2. Save custom strategy -> Update -> Backtest with deterministic bars -> Delete -> Restore defaults
    r_create = client.post(
        "/api/strategies",
        json={"name": "QA Sandbox Breakout", "target_mode": "SCALP", "python_code": good_code},
    )
    assert r_create.status_code == 200
    sid = r_create.json()["id"]

    r_upd = client.put(
        f"/api/strategies/{sid}",
        json={"name": "QA Sandbox Breakout v2", "target_mode": "BOTH", "python_code": good_code},
    )
    assert r_upd.status_code == 200

    df_bt = generate_random_walk_ohlcv(n_bars=180, freq_min=15, seed=77, start_price=2600.0)
    bars_payload = [
        {
            "time": row["time"].isoformat(),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "tick_volume": int(row["tick_volume"]),
            "spread": int(row["spread"]),
        }
        for _, row in df_bt.iterrows()
    ]
    r_bt = client.post(
        "/api/strategies/backtest",
        json={
            "strategy_id": sid,
            "strategy_code": good_code,
            "symbol": "GOLD#",
            "timeframe": "M15",
            "test_mode": "PIPELINE_REPLAY",
            "combine_mode": "STRATEGY_ONLY",
            "bars_count": 180,
            "bars_data": bars_payload,
        },
    )
    assert r_bt.status_code == 200
    bt = r_bt.json()
    assert "total_trades" in bt and "net_pnl_usd" in bt and "profit_factor" in bt and "trades" in bt

    r_del = client.delete(f"/api/strategies/{sid}")
    assert r_del.status_code == 200

    r_rest = client.post("/api/strategies/restore-defaults")
    assert r_rest.status_code == 200
    assert db_session.query(StrategyScript).filter(StrategyScript.is_builtin == True).count() >= 1  # noqa: E712


@pytest.mark.asyncio
async def test_end_to_end_propose_dsl_factory_shadow_radar_to_demo_gatechain(db_session):
    """Full end-to-end pipeline: propose -> DSL -> factory -> SHADOW on radar -> DEMO via GateChain + RiskGovernor."""
    promotion_manager.reset_live_eval_cache()
    db_session.query(CombinationShadowSignal).delete(synchronize_session=False)
    # Isolate from active DONT rules or banned setups left by earlier tests in xm_trading_v2_test
    db_session.query(OperatorRule).update({OperatorRule.active: False}, synchronize_session=False)
    db_session.query(AIInventedSetup).filter(
        AIInventedSetup.name == "QA_E2E_Gold_Range_Break"
    ).delete(synchronize_session=False)
    db_session.commit()

    pair = db_session.query(TradingPairBot).filter_by(symbol="GOLD#").first()
    if not pair:
        pair = TradingPairBot(symbol="GOLD#", asset_class="COMMODITIES", enabled=True, scalp_enabled=True, swing_enabled=True)
        db_session.add(pair)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    if st:
        st.active_account_type = "DEMO"
        st.execution_mode = "MONITOR"
        st.paper_trading_enabled = True
    db_session.commit()

    # 1. Propose + validate DSL + run Phase 4 factory (with isolated vault; never auto-LIVE!)
    dsl_raw = {
        "name": "QA_E2E_Gold_Range_Break",
        "symbol": "GOLD#",
        "signal_tf": "M15",
        "htf_filter": "NONE",
        "session_window": "ALL",
        "mode": "SCALP",
        "entry_type": "MARKET",
        "entry_trigger": {"kind": "RANGE_BREAKOUT", "lookback": 11, "close_confirm": True},
        "filters": [],
        "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.7, "sl_buffer_atr": 0.1},
        "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 50},
        "exit_profile": {"trail_mode": "HWM_TIERS", "be_trigger_r": 1.0, "be_offset_r": 0.1},
    }
    df_rw = generate_random_walk_ohlcv(n_bars=900, freq_min=15, seed=909, start_price=2600.0)
    vault = HoldoutVault.from_dataframe(df_rw, symbol="GOLD#", timeframe="M15")
    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=False))
    out = ai_sched.run_single_cycle(
        db_session,
        vault_override=vault,
        factory_config=FactoryValidationConfig(optuna_trials_per_top=0, optuna_top_k=0, max_workers=1, count_global_trials=True),
        override_dsl_raw=dsl_raw,
        force_execute=True,
    )
    assert out["status"] == "TESTED"
    combo_id = out["combination_id"]
    assert combo_id is not None
    assert out["combination_status"] not in ("SHADOW", "DEMO", "LIVE_SMALL", "LIVE")

    # 2. Simulate passing factory benchmark & promote BACKTEST_PASSED -> SHADOW via PromotionManager
    run = db_session.query(FactoryRun).filter_by(id=out["factory_run_id"]).first()
    db_session.add(
        FactoryBacktestResult(
            run_id=run.id, combination_id=combo_id, window_type="WF_OOS",
            trades=120, win_rate=Decimal("0.55"), profit_factor=Decimal("1.45"),
            expectancy_r=Decimal("0.22"), expectancy_ci_low=Decimal("0.05"), expectancy_ci_high=Decimal("0.39"),
            max_dd_r=Decimal("4.5"), mc_dd95_r=Decimal("6.0"), sharpe=Decimal("1.3"),
            deflated_sharpe=Decimal("0.9"), fdr_q=Decimal("0.03"), score=Decimal("1.5"),
            passed=True, fail_reasons_json="[]",
        )
    )
    db_session.add(CombinationLifecycle(combination_id=combo_id, status="BACKTEST_PASSED", reason="QA benchmark"))
    db_session.commit()

    sh_lc = promotion_manager.promote_combination(
        db_session, combination_id=combo_id, target_status="SHADOW", approved_by="Tushar", manual_approval=True, reason="QA E2E"
    )
    assert sh_lc["status"] == "SHADOW"

    # 3. Live radar evaluates SHADOW combo -> logs CombinationShadowSignal with ZERO broker orders
    t0 = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
    rows = [
        {"time": t0 + timedelta(minutes=15 * i), "open": 2640.0 + (i % 4) * 0.3, "high": 2641.2 + (i % 4) * 0.3,
         "low": 2639.0 + (i % 4) * 0.3, "close": 2640.2 + (i % 4) * 0.3, "tick_volume": 120, "spread": 18}
        for i in range(79)
    ] + [
        {"time": t0 + timedelta(minutes=15 * 79), "open": 2641.5, "high": 2655.5, "low": 2641.0,
         "close": 2655.0, "tick_volume": 350, "spread": 18}
    ]
    df_live = pd.DataFrame(rows)
    tfs = {"M1": df_live, "M15": df_live, "H1": df_live, "H4": df_live, "D1": df_live}
    trades_before = db_session.query(TradeLedger).count()
    sched = LiveIntervalScheduler(session_factory=sessionmaker(bind=db_session.get_bind()))
    with patch("backend.app.ai_brain.scheduler.is_symbol_trading_open", return_value=True), patch(
        "backend.app.ai_brain.scheduler.gemini_supervisor.analyze_pair", new_callable=AsyncMock
    ) as mock_gem:
        mock_gem.return_value = SimpleNamespace(
            id=None, decision="WAIT", recommended_mode="SCALP", confidence=Decimal("0.5"),
            entry_price=Decimal("0"), stop_loss=Decimal("0"), tp1=Decimal("0"), tp2=Decimal("0"),
            thesis_text="WAIT", market_regime="RANGE", raw_json="{}", setup_archetype="NONE",
            execution_status="WAITING", upcoming_setup_json=None, readiness_pct=0,
        )
        await sched.execute_pair_scan("GOLD#", custom_timeframe_dfs=tfs, db=db_session, bypass_circuit_breaker=True)

    assert db_session.query(CombinationShadowSignal).filter_by(combination_id=combo_id).count() == 1
    assert db_session.query(TradeLedger).count() == trades_before

    # 4. Seed 30 positive resolved shadow signals & advance clock >=14d -> promote SHADOW -> DEMO
    for k in range(30):
        db_session.add(
            CombinationShadowSignal(
                combination_id=combo_id,
                symbol="GOLD#",
                direction="BUY",
                mode="SCALP",
                entry_price=Decimal("2650.00"),
                sl=Decimal("2640.00"),
                tp1=Decimal("2665.00"),
                tp2=Decimal("2675.00"),
                signal_time_utc=now_utc() + timedelta(hours=k + 1),
                resolved=True,
                counterfactual_r=Decimal("0.35"),
                exit_reason="TP_HIT",
            )
        )
    db_session.commit()

    demo_lc = promotion_manager.promote_combination(
        db_session,
        combination_id=combo_id,
        target_status="DEMO",
        approved_by="Tushar",
        manual_approval=True,
        reason="QA E2E DEMO",
        now_dt=now_utc() + timedelta(days=16),
    )
    assert demo_lc["status"] == "DEMO"

    # 5. Automatic promotion to LIVE_SMALL MUST fail with ManualApprovalRequiredError
    with pytest.raises(ManualApprovalRequiredError):
        promotion_manager.promote_combination(
            db_session, combination_id=combo_id, target_status="LIVE_SMALL", approved_by="auto_bot", manual_approval=False
        )

    # 6. DEMO signal dispatch ALWAYS traverses GateChain + RiskGovernor (zero bypass!)
    st.execution_mode = "AUTO"
    st.active_account_type = "DEMO"
    db_session.commit()
    disp = await promotion_manager.dispatch_combination_signal(
        db=db_session,
        combination_id=combo_id,
        symbol="GOLD#",
        direction="BUY",
        entry_price=2655.0,
        sl=2645.0,
        tp1=2670.0,
        tp2=2680.0,
        mode="SCALP",
        spread_points=18,
        htf_bias_consensus="BULLISH",
        m15_atr_14=5.0,
        now_dt=datetime(2026, 12, 9, 13, 0, tzinfo=timezone.utc),  # Wed London/NY overlap
    )
    assert disp["lifecycle_status"] == "DEMO"
    assert "gate_result" in disp
