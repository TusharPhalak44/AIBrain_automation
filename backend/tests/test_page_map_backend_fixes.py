"""Tests for PAGE_MAP_AND_MERGE_PLAN §5 backend fixes & §4 rule-status consolidation.

Covers:
1. Live radar (`execute_pair_scan`) wired to `PromotionManager.dispatch_combination_signal`
   (SHADOW logs CombinationShadowSignal with ZERO orders & per-bar dedupe; BACKTEST_PASSED skipped).
2. Pre-LLM data readiness selection skips unready pair×TF cells BEFORE invoking the LLM.
3. LLM error classification (`LLM_SSL_ERROR`, `LLM_RATE_LIMIT_429`, `LLM_JSON_TRUNCATED`) & daily error budget.
4. Heatmap per-reason histogram + review-queue auto-expiry of REJECTED / INSUFFICIENT_DATA / FAILED items.
5. Operator rules bulk-action & clean separation between `operator_rules` and `learned_pair_rules` counts.
6. `/api/ai-brain/rules/{id}/status` delegates cleanly to `/api/learning/rules/{id}/status`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest

from backend.app.ai_brain.scheduler import LiveIntervalScheduler
from backend.app.api.routes.ai_brain import brain_router
from backend.app.api.routes.ai_research import router as ai_research_router
from backend.app.api.routes.learning import router as learning_router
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
    LearnedPairRule,
    OperatorRule,
    TradeLedger,
    TradingPairBot,
)
from backend.app.db.session import get_db
from backend.app.strategy_factory.promotion_manager import promotion_manager
from backend.app.strategy_factory.research_scheduler import (
    AIResearchScheduler,
    auto_expire_stale_pending_proposals,
    get_daily_llm_error_stats,
    get_or_create_research_config,
    select_next_research_target,
)
from backend.app.strategy_factory.setup_dsl import normalize_dsl_setup
from backend.app.strategy_factory.strategy_generator import (
    StrategyGenerator,
    build_pair_setup_heatmap,
    classify_llm_api_exception,
)


def _make_client(db_session):
    app = FastAPI()
    app.include_router(ai_research_router, prefix="/api")
    app.include_router(brain_router, prefix="/api")
    app.include_router(learning_router, prefix="/api")

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _make_breakout_bars(n: int = 80, start_dt: datetime | None = None) -> pd.DataFrame:
    """Create deterministic closed bars ending with a strong upward breakout bar."""
    t0 = start_dt or datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)  # Wednesday London session
    rows = []
    for i in range(n):
        t = t0 + timedelta(minutes=15 * i)
        if i < n - 1:
            base = 2640.0 + (i % 4) * 0.4
            rows.append(
                {
                    "time": t,
                    "open": base,
                    "high": base + 1.2,
                    "low": base - 1.2,
                    "close": base + 0.3,
                    "tick_volume": 120,
                    "spread": 18,
                }
            )
        else:
            # Final closed bar decisively breaks above 12-bar range with strong body
            rows.append(
                {
                    "time": t,
                    "open": 2642.0,
                    "high": 2656.0,
                    "low": 2641.5,
                    "close": 2655.0,
                    "tick_volume": 350,
                    "spread": 18,
                }
            )
    return pd.DataFrame(rows)


@pytest.mark.asyncio
async def test_live_radar_wires_shadow_dsl_combination_without_orders(db_session):
    """Verify execute_pair_scan evaluates SHADOW DSL combos -> logs CombinationShadowSignal, 0 orders, deduped."""
    promotion_manager.reset_live_eval_cache()
    db_session.query(CombinationShadowSignal).delete(synchronize_session=False)
    db_session.commit()

    # Ensure GOLD# pair & MONITOR mode
    pair = db_session.query(TradingPairBot).filter_by(symbol="GOLD#").first()
    if not pair:
        pair = TradingPairBot(symbol="GOLD#", asset_class="METAL", enabled=True, scalp_enabled=True, swing_enabled=True)
        db_session.add(pair)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    if st:
        st.execution_mode = "MONITOR"
        st.active_account_type = "DEMO"
    db_session.commit()

    # Create a real AI-invented DSL setup (RANGE_BREAKOUT) + SHADOW Combination
    dsl_raw = {
        "name": "GOLD_M15_Radar_Shadow_Breakout",
        "symbol": "GOLD#",
        "signal_tf": "M15",
        "htf_filter": "NONE",
        "session_window": "ALL",
        "mode": "SCALP",
        "entry_type": "MARKET",
        "entry_trigger": {"kind": "RANGE_BREAKOUT", "lookback": 10, "close_confirm": True},
        "filters": [],
        "sl_profile": {"sl_mode": "ATR_MULT", "atr_period": 14, "atr_mult": 1.5, "sl_buffer_atr": 0.1},
        "tp_profile": {"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5, "partial_pct_at_tp1": 50},
        "exit_profile": {"trail_mode": "HWM_TIERS", "be_trigger_r": 1.0, "be_offset_r": 0.1},
    }
    dsl_res = normalize_dsl_setup(dsl_raw)
    assert dsl_res.ok and dsl_res.spec is not None, f"DSL normalization failed: {dsl_res.error}"
    dsl_spec = dsl_res.spec
    family_id = f"ai_dsl_{dsl_res.logic_hash[:10]}"
    existing_inv = db_session.query(AIInventedSetup).filter_by(family_id=family_id).first()
    if existing_inv is None:
        db_session.add(
            AIInventedSetup(
                family_id=family_id,
                logic_hash=dsl_res.logic_hash,
                name=dsl_spec.name,
                symbol_scope="GOLD#",
                dsl_json=json.dumps(dsl_spec.model_dump()),
                plain_english_logic="Range 10-bar breakout",
                rationale="Radar shadow test",
                status="KEPT",
                source="LLM_NEW_SETUP",
                llm_model="gemini-3.6-flash",
                created_at_utc=now_utc(),
                updated_at_utc=now_utc(),
            )
        )
        db_session.flush()

    shadow_combo = Combination(
        combo_hash=f"radar_sh_{family_id}"[:64],
        strategy_id=family_id,
        params_json="{}",
        symbol="GOLD#",
        signal_tf="M15",
        trigger_tf="M15",
        htf_filter="NONE",
        session_window="ALL",
        days_json="[0,1,2,3,4,5,6]",
        news_filter_json="{}",
        entry_rule_json=json.dumps({"entry_type": "MARKET"}),
        sl_rule_json=json.dumps({"sl_mode": "ATR_MULT", "atr_mult": 1.5}),
        tp_rule_json=json.dumps({"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5}),
        exit_profile_json="{}",
        regime_filter_json=json.dumps({"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0}),
    )
    bt_only_combo = Combination(
        combo_hash=f"radar_bt_{family_id}"[:64],
        strategy_id=family_id,
        params_json="{}",
        symbol="GOLD#",
        signal_tf="M15",
        trigger_tf="M15",
        htf_filter="NONE",
        session_window="ALL",
        days_json="[0,1,2,3,4,5,6]",
        news_filter_json="{}",
        entry_rule_json=json.dumps({"entry_type": "MARKET"}),
        sl_rule_json=json.dumps({"sl_mode": "ATR_MULT", "atr_mult": 1.5}),
        tp_rule_json=json.dumps({"tp_mode": "FIXED_R", "tp1_r": 1.5, "tp2_r": 2.5}),
        exit_profile_json="{}",
        regime_filter_json=json.dumps({"regime": "ANY", "vol_pct_min": 0.0, "vol_pct_max": 100.0}),
    )
    db_session.add_all([shadow_combo, bt_only_combo])
    db_session.flush()
    db_session.add_all(
        [
            CombinationLifecycle(
                combination_id=shadow_combo.id,
                status="SHADOW",
                reason="Test SHADOW promotion",
            ),
            CombinationLifecycle(
                combination_id=bt_only_combo.id,
                status="BACKTEST_PASSED",
                reason="Should NOT be dispatched by live radar",
            ),
        ]
    )
    db_session.commit()

    df_m15 = _make_breakout_bars(80)
    tfs = {"M1": df_m15, "M15": df_m15, "H1": df_m15, "H4": df_m15, "D1": df_m15}
    trades_before = db_session.query(TradeLedger).count()

    from sqlalchemy.orm import sessionmaker

    sched = LiveIntervalScheduler(session_factory=sessionmaker(bind=db_session.get_bind()))
    # Patch Gemini analyze_pair to deterministic WAIT so only the wired factory combination runs
    with patch("backend.app.ai_brain.scheduler.is_symbol_trading_open", return_value=True), patch(
        "backend.app.ai_brain.scheduler.gemini_supervisor.analyze_pair", new_callable=AsyncMock
    ) as mock_gem:
        mock_gem.return_value = SimpleNamespace(
            id=None,
            decision="WAIT",
            recommended_mode="SCALP",
            confidence=Decimal("0.5"),
            entry_price=Decimal("0.0"),
            stop_loss=Decimal("0.0"),
            tp1=Decimal("0.0"),
            tp2=Decimal("0.0"),
            thesis_text="Neutral",
            market_regime="RANGE",
            raw_json="{}",
            setup_archetype="NONE",
            execution_status="WAITING",
            upcoming_setup_json=None,
            readiness_pct=0,
        )
        await sched.execute_pair_scan("GOLD#", custom_timeframe_dfs=tfs, db=db_session, bypass_circuit_breaker=True)

        # 1. SHADOW combination emitted exactly 1 CombinationShadowSignal and placed ZERO broker orders!
        sigs = (
            db_session.query(CombinationShadowSignal)
            .filter(CombinationShadowSignal.combination_id == shadow_combo.id)
            .all()
        )
        assert len(sigs) == 1
        assert sigs[0].direction == "BUY"
        assert db_session.query(TradeLedger).count() == trades_before

        # 2. BACKTEST_PASSED combination MUST NOT emit shadow signals or orders
        bt_sigs = (
            db_session.query(CombinationShadowSignal)
            .filter(CombinationShadowSignal.combination_id == bt_only_combo.id)
            .all()
        )
        assert len(bt_sigs) == 0

        # 3. Second scan on the exact same closed bar MUST dedupe (still exactly 1 shadow signal)
        await sched.execute_pair_scan("GOLD#", custom_timeframe_dfs=tfs, db=db_session, bypass_circuit_breaker=True)
        sigs_after = (
            db_session.query(CombinationShadowSignal)
            .filter(CombinationShadowSignal.combination_id == shadow_combo.id)
            .all()
        )
        assert len(sigs_after) == 1

    # Clean up test shadow/bt combinations so subsequent tests start clean
    db_session.query(CombinationShadowSignal).filter(
        CombinationShadowSignal.combination_id.in_([shadow_combo.id, bt_only_combo.id])
    ).delete(synchronize_session=False)
    db_session.query(CombinationLifecycle).filter(
        CombinationLifecycle.combination_id.in_([shadow_combo.id, bt_only_combo.id])
    ).delete(synchronize_session=False)
    db_session.delete(shadow_combo)
    db_session.delete(bt_only_combo)
    db_session.commit()


def test_pre_llm_data_gate_skips_unready_cells_before_calling_llm(db_session):
    """Scheduler pre-checks real data readiness and skips unready (pair, tf) cells BEFORE calling the LLM."""
    def _fake_readiness(sym: str, tf: str):
        if sym.upper() == "GOLD#" and tf.upper() == "H1":
            return True, None, {}, "mock_parquet", "OK"
        return False, None, {}, "mock_parquet", f"INSUFFICIENT_HISTORY: {sym} {tf}"

    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        side_effect=_fake_readiness,
    ):
        sym, setup, tf, _reason, _parent = select_next_research_target(
            db_session,
            pairs=["AUDUSD#", "GOLD#"],
            setups=["ema_pullback_v1"],
            timeframes=["M15", "H1"],
            check_data_readiness=True,
        )
        assert sym == "GOLD#"
        assert tf == "H1"


def test_llm_error_classification_and_daily_error_budget(db_session):
    """Verify SSL/429/503/truncated-JSON error classification & visible daily error budget in /status."""
    assert classify_llm_api_exception(RuntimeError("A certificate chain processed, SSL failed")) == "LLM_SSL_ERROR"
    assert classify_llm_api_exception(RuntimeError("429 RESOURCE_EXHAUSTED quota")) == "LLM_RATE_LIMIT_429"
    assert classify_llm_api_exception(RuntimeError("503 UNAVAILABLE overloaded")) == "LLM_SERVICE_503"

    cfg = get_or_create_research_config(db_session)
    cfg.llm_backoff_until_utc = None
    cfg.llm_consecutive_failures = 0
    cfg.enabled_pairs_json = json.dumps(["GOLD#"])
    cfg.enabled_setups_json = json.dumps(["ema_pullback_v1"])
    cfg.timeframes_json = json.dumps(["H1"])
    db_session.commit()

    class TruncatedJsonClient:
        class models:
            @staticmethod
            def generate_content(model, contents, config):
                return SimpleNamespace(
                    text='{"symbol": "GOLD#", "rationale": "Unterminated string cut off mid-way',
                    usage_metadata=SimpleNamespace(
                        prompt_token_count=100,
                        candidates_token_count=50,
                        thoughts_token_count=0,
                        cached_content_token_count=0,
                        total_token_count=150,
                    ),
                )

    ai_sched = AIResearchScheduler(generator=StrategyGenerator(use_llm=True, timeout_sec=2.0))
    with patch(
        "backend.app.strategy_factory.research_scheduler.check_real_data_readiness",
        return_value=(True, None, {}, "mock_cache", "OK"),
    ), patch(
        "backend.app.ai_brain.gemini_supervisor.gemini_supervisor.get_client",
        return_value=(TruncatedJsonClient(), "gemini-3.6-flash"),
    ):
        out = ai_sched.run_single_cycle(db_session, force_execute=False)
        assert out["status"] == "LLM_ERROR"
        assert out["code"] == "LLM_INVALID_JSON"
        assert out["error_class"] == "LLM_JSON_TRUNCATED"

    stats = get_daily_llm_error_stats(db_session)
    assert stats["errors_today"] >= 1
    assert stats["error_breakdown"].get("LLM_JSON_TRUNCATED", 0) >= 1

    client = _make_client(db_session)
    resp = client.get("/api/ai-research/status")
    assert resp.status_code == 200
    body = resp.json()
    assert "llm_error_stats" in body
    assert body["llm_error_stats"]["errors_today"] >= 1
    assert "daily_error_budget" in body["llm_error_stats"]

    # Reset backoff state & test error proposal so subsequent tests stay isolated
    cfg.llm_backoff_until_utc = None
    cfg.llm_consecutive_failures = 0
    cfg.llm_last_error = None
    if out.get("proposal_id"):
        err_p = db_session.query(AIStrategyProposal).filter_by(id=out["proposal_id"]).first()
        if err_p is not None:
            db_session.delete(err_p)
    db_session.commit()


def test_heatmap_fail_reason_histogram_and_queue_auto_expiry(db_session):
    """Verify normalized fail-reason histogram on heatmap + auto-expiry of REJECTED/INSUFFICIENT_DATA pending proposals."""
    run = FactoryRun(
        started_at_utc=now_utc(),
        finished_at_utc=now_utc(),
        strategy_family="ai_lab:ema_pullback_v1",
        code_version_git_sha="ai-strategy-lab",
        n_trials=1,
        total_trials_cumulative=1,
        status="COMPLETED",
    )
    db_session.add(run)
    db_session.flush()

    c_ins = Combination(
        combo_hash="hist_insuff_001" + "0" * 49,
        strategy_id="ema_pullback_v1",
        params_json="{}",
        symbol="GOLD#",
        signal_tf="H1",
        trigger_tf="H1",
        htf_filter="H4",
        session_window="ALL",
    )
    c_pass = Combination(
        combo_hash="hist_passed_002" + "0" * 49,
        strategy_id="ema_pullback_v1",
        params_json="{}",
        symbol="GOLD#",
        signal_tf="H1",
        trigger_tf="H1",
        htf_filter="H4",
        session_window="ALL",
    )
    db_session.add_all([c_ins, c_pass])
    db_session.flush()

    db_session.add_all(
        [
            CombinationLifecycle(combination_id=c_ins.id, status="INSUFFICIENT_DATA"),
            CombinationLifecycle(combination_id=c_pass.id, status="BACKTEST_PASSED"),
            FactoryBacktestResult(
                run_id=run.id,
                combination_id=c_ins.id,
                window_type="IS",
                trades=42,
                win_rate=Decimal("0.45"),
                profit_factor=Decimal("0.85"),
                expectancy_r=Decimal("-0.12"),
                max_dd_r=Decimal("8.0"),
                sharpe=Decimal("-0.2"),
                deflated_sharpe=Decimal("0.01"),
                fdr_q=Decimal("1.0"),
                score=Decimal("-999.0"),
                passed=False,
                fail_reasons_json=json.dumps(["INSUFFICIENT_IS_TRADES (42 < 100)", "IS_NON_POSITIVE (-0.12)"]),
            ),
        ]
    )

    p_stale = AIStrategyProposal(
        proposal_hash="e1" * 32,
        symbol="GOLD#",
        timeframe="H1",
        setup_type="ema_pullback_v1",
        strategy_id="ema_pullback_v1",
        spec_json='{"symbol":"GOLD#","signal_tf":"H1"}',
        rationale="Stale insufficient proposal",
        status="TESTED",
        operator_review_status="PENDING",
        combination_id=c_ins.id,
    )
    p_valid = AIStrategyProposal(
        proposal_hash="e2" * 32,
        symbol="GOLD#",
        timeframe="H1",
        setup_type="ema_pullback_v1",
        strategy_id="ema_pullback_v1",
        spec_json='{"symbol":"GOLD#","signal_tf":"H1"}',
        rationale="Valid passed proposal",
        status="TESTED",
        operator_review_status="PENDING",
        combination_id=c_pass.id,
    )
    db_session.add_all([p_stale, p_valid])
    db_session.commit()

    # Heatmap carries normalized per-reason histogram
    hm = build_pair_setup_heatmap(db_session, pairs=["GOLD#"], setups=["ema_pullback_v1"])
    assert len(hm) == 1
    assert hm[0]["fail_reason_histogram"].get("INSUFFICIENT_IS_TRADES", 0) >= 1
    assert hm[0]["fail_reason_histogram"].get("IS_NON_POSITIVE", 0) >= 1
    assert hm[0]["top_fail_reason"] in ("INSUFFICIENT_IS_TRADES", "IS_NON_POSITIVE")

    # Auto-expire removes stale INSUFFICIENT_DATA pending row, preserves BACKTEST_PASSED pending row
    expired = auto_expire_stale_pending_proposals(db_session)
    assert p_stale.id in expired
    assert p_valid.id not in expired
    db_session.refresh(p_stale)
    db_session.refresh(p_valid)
    assert p_stale.operator_review_status == "AUTO_EXPIRED"
    assert p_valid.operator_review_status == "PENDING"

    # Approving an AUTO_EXPIRED proposal is strictly refused with 400 APPROVE_BLOCKED
    client = _make_client(db_session)
    r_app = client.post(f"/api/ai-research/proposals/{p_stale.id}/review", json={"action": "APPROVE"})
    assert r_app.status_code == 400
    assert "APPROVE_BLOCKED" in str(r_app.json().get("detail", ""))


def test_operator_rules_bulk_action_and_rule_status_alias(db_session):
    """Verify operator rules bulk action, count separation, and /api/ai-brain/rules/{id}/status alias."""
    # Seed 1 confirmed inactive OperatorRule + 1 unconfirmed inactive OperatorRule
    r_conf = OperatorRule(
        rule_text="Do not trade GOLD in ASIA",
        rule_type="DONT",
        scope_pair="GOLD#",
        scope_setup="ALL",
        scope_session="ASIA",
        active=False,
        confirmed_by="operator",
        confirmed_at_utc=now_utc(),
        created_at_utc=now_utc(),
        updated_at_utc=now_utc(),
    )
    r_unconf = OperatorRule(
        rule_text="Draft rule never confirmed",
        rule_type="DONT",
        scope_pair="EURUSD#",
        scope_setup="ALL",
        scope_session="ALL",
        active=False,
        confirmed_by=None,
        confirmed_at_utc=None,
        created_at_utc=now_utc(),
        updated_at_utc=now_utc(),
    )
    # Seed 1 LearnedPairRule for alias check
    lpr = LearnedPairRule(
        rule_code="TEST_ALIAS_SINGLE_PATH_001",
        symbol="GOLD#",
        mode="SCALP",
        status="CANDIDATE",
        condition_json=json.dumps({"field": "spread_pct_of_sl", "op": ">", "value": 25.0}),
        action_json=json.dumps({"decision": "WAIT"}),
        created_at_utc=now_utc(),
    )
    db_session.add_all([r_conf, r_unconf, lpr])
    db_session.commit()

    client = _make_client(db_session)

    # 1. Alias `/api/ai-brain/rules/{id}/status` delegates cleanly to learning single write path (supports SHADOW + updates last_scored_at_utc)
    r_st = client.post(f"/api/ai-brain/rules/{lpr.id}/status", json={"status": "SHADOW"})
    assert r_st.status_code == 200
    assert r_st.json()["new_status"] == "SHADOW"
    db_session.refresh(lpr)
    assert lpr.status == "SHADOW"
    assert lpr.last_scored_at_utc is not None

    # 2. Bulk activate confirmed operator rules -> activates r_conf, leaves r_unconf inactive
    r_act = client.post("/api/ai-research/rules/bulk-action", json={"action": "ACTIVATE_CONFIRMED"})
    assert r_act.status_code == 200
    assert r_act.json()["affected_count"] >= 1
    db_session.refresh(r_conf)
    db_session.refresh(r_unconf)
    assert r_conf.active is True
    assert r_unconf.active is False

    # 3. Status cleanly reports operator_rules counts separately from live_gate_rules_count
    st_body = client.get("/api/ai-research/status").json()
    assert st_body["active_rules_count"] >= 1
    assert st_body["inactive_rules_count"] >= 1
    assert "live_gate_rules_count" in st_body
    assert "fail_reason_histogram" in st_body

    # 4. Bulk delete inactive removes unconfirmed draft rule without touching active rule
    r_del = client.post("/api/ai-research/rules/bulk-action", json={"action": "DELETE_INACTIVE"})
    assert r_del.status_code == 200
    assert db_session.query(OperatorRule).filter_by(id=r_unconf.id).first() is None
    assert db_session.query(OperatorRule).filter_by(id=r_conf.id).first() is not None

    # Clean up test rules so later tests in the shared session DB stay completely isolated
    db_session.delete(r_conf)
    db_session.delete(lpr)
    db_session.commit()
