"""AIBrain V4 Phase 3 Tests: Feature Store, Leakage Guard, Pattern Miner (FDR),
Counterfactual Exit Parity, Rule Lifecycle & Safety Rails, Adaptive Risk & Live Edge Gate,
Walk-Forward Parameter Optimizer, Lessons Memory, and Idempotent Nightly Job + Learning API."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import numpy as np
import pandas as pd
import pytest

from backend.app.ai_brain.forensic_learner import assert_no_post_entry_leakage
from backend.app.ai_brain.learning.counterfactual_simulator import (
    resolve_pending_counterfactuals,
    simulate_counterfactual_trade,
)
from backend.app.ai_brain.learning.feature_store import (
    assert_no_feature_leakage,
    record_trade_feature,
)
from backend.app.ai_brain.learning.lessons_memory import (
    get_prompt_learning_context,
    sync_lessons_from_rules,
)
from backend.app.ai_brain.learning.lifecycle_manager import (
    detect_live_rule_contradictions,
    run_lifecycle_transitions,
)
from backend.app.ai_brain.learning.nightly_job import run_learning_cycle
from backend.app.ai_brain.learning.param_optimizer import run_anchored_walk_forward_optimization
from backend.app.ai_brain.learning.pattern_miner import mine_patterns
from backend.app.ai_brain.learning.scorecard_engine import (
    LIVE_EDGE_OVERRIDE_PHRASE,
    check_live_edge_gate,
    compute_adaptive_risk_multiplier,
    record_live_edge_gate_override,
)
from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import (
    AppSettings,
    LearnedPairRule,
    LearningRun,
    ParamSet,
    SystemHealthEvent,
    TradeFeature,
    ValidatedLesson,
)


def test_phase3_leakage_guard_rejects_outcome_fields():
    """Outcome fields from feature store MUST be rejected before rule proposal or mining."""
    clean_payload = {
        "symbol": "GOLD#",
        "mode": "SCALP",
        "direction": "BUY",
        "spread_pct_of_sl": 12.5,
        "adr_used_pct": 55.0,
    }
    assert_no_feature_leakage(clean_payload)
    assert_no_post_entry_leakage(clean_payload)

    for forbidden_key in ("realized_r", "would_have_r", "realized_pnl_usd", "exit_reason", "net_pnl", "mae_r"):
        poisoned = {**clean_payload, forbidden_key: -1.0}
        with pytest.raises(ValueError, match="LEAKAGE"):
            assert_no_feature_leakage(poisoned)
        with pytest.raises(ValueError, match="LEAKAGE"):
            assert_no_post_entry_leakage(poisoned)


def test_phase3_pattern_miner_finds_planted_effect_and_rejects_pure_noise():
    """Miner with chronological embargo split + bootstrap CI + BH FDR finds real effect and rejects noise."""
    rng = np.random.default_rng(12345)
    n = 240
    base_ts = datetime(2026, 9, 1, 8, 0, tzinfo=timezone.utc)
    times = [base_ts + timedelta(hours=2 * i) for i in range(n)]

    # 1. Synthetic dataset WITH a strong planted real effect: spread_pct_of_sl > 20 loses badly (-1.1R vs +0.55R)
    spread_vals = rng.choice([8.0, 14.0, 26.0], size=n, p=[0.40, 0.35, 0.25])
    r_planted = np.where(
        spread_vals > 20.0,
        rng.normal(-1.10, 0.35, size=n),
        rng.normal(+0.55, 0.45, size=n),
    )
    df_planted = pd.DataFrame({
        "entry_time_utc": times,
        "spread_pct_of_sl": spread_vals,
        "adr_used_pct": rng.uniform(20.0, 90.0, size=n),
        "sl_atr_mult": rng.uniform(1.1, 2.2, size=n),
        "planned_rr": rng.uniform(1.6, 2.8, size=n),
        "session": rng.choice(["LONDON", "NEW_YORK", "ASIAN"], size=n),
        "htf_bias_conflict": rng.choice([False, True], size=n, p=[0.85, 0.15]),
        "effective_r": r_planted,
    })

    res_planted = mine_patterns(
        df_planted,
        min_history=100,
        min_support=30,
        fdr_alpha=0.10,
        n_boot=300,
        n_perm=300,
        seed=42,
        include_conjunctions=False,
    )
    assert res_planted["hypotheses_tested"] >= 5
    eligible = res_planted["eligible_hypotheses"]
    assert len(eligible) >= 1, f"Planted real effect was not discovered: {res_planted['rejected_hypotheses']}"
    found_spread = any(
        h["condition"].get("field") == "spread_pct_of_sl" and h["condition"].get("value") in (15.0, 20.0, 25.0)
        for h in eligible
    )
    assert found_spread is True

    # 2. Pure random noise dataset (zero true effect across all features) => MUST NOT promote anything!
    rng_noise = np.random.default_rng(999)
    df_noise = pd.DataFrame({
        "entry_time_utc": times,
        "spread_pct_of_sl": rng_noise.uniform(5.0, 30.0, size=n),
        "adr_used_pct": rng_noise.uniform(10.0, 100.0, size=n),
        "sl_atr_mult": rng_noise.uniform(0.7, 3.8, size=n),
        "planned_rr": rng_noise.uniform(1.2, 3.0, size=n),
        "session": rng_noise.choice(["LONDON", "NEW_YORK", "ASIAN", "OFF_HOURS"], size=n),
        "htf_bias_conflict": rng_noise.choice([False, True], size=n),
        "effective_r": rng_noise.normal(0.0, 1.0, size=n),
    })
    res_noise = mine_patterns(
        df_noise,
        min_history=100,
        min_support=30,
        fdr_alpha=0.10,
        n_boot=300,
        n_perm=300,
        seed=42,
        include_conjunctions=False,
    )
    assert len(res_noise["eligible_hypotheses"]) == 0, (
        f"Pure random noise falsely promoted hypotheses: {res_noise['eligible_hypotheses']}"
    )


def test_phase3_counterfactual_simulator_exit_parity(db_session):
    """Counterfactual simulator uses PositionManager bar step + XM friction for exact backtester exit parity."""
    entry_t = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    # Case A: Clean SL hit on bar 2
    bars_sl = pd.DataFrame([
        {"time": entry_t + timedelta(minutes=1), "open": 2650.0, "high": 2652.0, "low": 2648.0, "close": 2649.0, "spread": 10},
        {"time": entry_t + timedelta(minutes=2), "open": 2649.0, "high": 2649.5, "low": 2639.0, "close": 2640.0, "spread": 10},
    ])
    res_sl = simulate_counterfactual_trade(
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        entry_price=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2675.0,
        entry_time_utc=entry_t,
        future_bars_df=bars_sl,
    )
    assert res_sl["resolved"] is True
    assert res_sl["would_have_exit_reason"] == "SL_HIT"
    assert res_sl["would_have_r"] < -0.95  # -1.0R plus spread/slippage friction

    # Case B: TP1 partial (70%) on bar 1 then TP2 runner on bar 2
    bars_tp = pd.DataFrame([
        {"time": entry_t + timedelta(minutes=1), "open": 2650.0, "high": 2666.0, "low": 2649.0, "close": 2665.5, "spread": 10},
        {"time": entry_t + timedelta(minutes=2), "open": 2665.5, "high": 2676.0, "low": 2664.0, "close": 2675.5, "spread": 10},
    ])
    res_tp = simulate_counterfactual_trade(
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        entry_price=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2675.0,
        entry_time_utc=entry_t,
        future_bars_df=bars_tp,
    )
    assert res_tp["resolved"] is True
    assert res_tp["would_have_exit_reason"] == "TP_HIT"
    # Blended R = 0.70 * 1.5R + 0.30 * 2.5R = 1.80R minus modest friction -> ~1.70R..1.80R
    assert 1.50 < res_tp["would_have_r"] <= 1.85


def test_phase3_lifecycle_transitions_overfiltering_and_contradictions(db_session):
    """Test SHADOW->LIVE promotion (n>=20), LIVE->DEPRECATED demotion, >60% over-filtering revert, and contradictions."""
    db_session.query(TradeFeature).delete(synchronize_session=False)
    db_session.query(LearnedPairRule).filter(
        LearnedPairRule.symbol.in_(["GOLD#", "EURUSD#", "BTCUSD#"])
        | LearnedPairRule.rule_code.like("TEST_LC_%")
    ).delete(synchronize_session=False)
    db_session.query(SystemHealthEvent).filter_by(component="LEARNING_ENGINE").delete(synchronize_session=False)
    db_session.commit()

    now = now_utc()
    # 1. SHADOW rule with 22 losing counterfactuals (-1.0R each) => promotes to LIVE
    r_shadow = LearnedPairRule(
        rule_code="TEST_LC_SHADOW_PROMOTE",
        symbol="GOLD#",
        mode="SCALP",
        status="SHADOW",
        condition_json=json.dumps({"field": "spread_pct_of_sl", "op": ">", "value": 22.0}),
        action_json=json.dumps({"decision": "WAIT"}),
        created_at_utc=now - timedelta(days=5),
    )
    # 2. LIVE rule whose matched setups were winners (+1.5R each) => auto-demotes to DEPRECATED
    r_demote = LearnedPairRule(
        rule_code="TEST_LC_LIVE_DEMOTE",
        symbol="EURUSD#",
        mode="SCALP",
        status="LIVE",
        condition_json=json.dumps({"field": "adr_used_pct", "op": ">", "value": 85.0}),
        action_json=json.dumps({"decision": "WAIT"}),
        created_at_utc=now - timedelta(days=3),
    )
    # 3. Contradictory LIVE rules on BTCUSD# (session == ASIAN vs session != ASIAN)
    r_c1 = LearnedPairRule(
        rule_code="TEST_LC_CONTRA_A",
        symbol="BTCUSD#",
        mode="SWING",
        status="LIVE",
        condition_json=json.dumps({"field": "session", "op": "==", "value": "ASIAN"}),
        action_json=json.dumps({"decision": "WAIT"}),
        created_at_utc=now - timedelta(days=2),
    )
    r_c2 = LearnedPairRule(
        rule_code="TEST_LC_CONTRA_B",
        symbol="BTCUSD#",
        mode="SWING",
        status="LIVE",
        condition_json=json.dumps({"field": "session", "op": "!=", "value": "ASIAN"}),
        action_json=json.dumps({"decision": "WAIT"}),
        created_at_utc=now - timedelta(days=1),
    )
    db_session.add_all([r_shadow, r_demote, r_c1, r_c2])
    db_session.commit()

    # Seed 22 shadow-matched losing trades on GOLD# (taken, realized_r = -1.0 -> benefit = +1.0R)
    for i in range(22):
        record_trade_feature(
            db_session,
            symbol="GOLD#",
            mode="SCALP",
            direction="BUY",
            source="PAPER",
            status="TAKEN",
            entry_price=2650.0 + i * 0.1,
            sl=2640.0,
            tp1=2665.0,
            tp2=2675.0,
            entry_time_utc=now - timedelta(hours=30 - i),
            shadow_rule_hits=["TEST_LC_SHADOW_PROMOTE"],
            realized_r=-1.0,
            dedup_key=f"lc_sh_{i}",
            commit=False,
        )

    # Seed 22 blocked-by-rule winning counterfactuals on EURUSD# (would_have_r = +1.5R -> benefit = -1.5R)
    for i in range(22):
        tf = record_trade_feature(
            db_session,
            symbol="EURUSD#",
            mode="SCALP",
            direction="BUY",
            source="BLOCKED",
            status="BLOCKED",
            entry_price=1.0800 + i * 0.0001,
            sl=1.0770,
            tp1=1.0845,
            tp2=1.0875,
            entry_time_utc=now - timedelta(hours=30 - i),
            blocked_by_gate="LEARNED_RULE",
            blocked_by_rule_code="TEST_LC_LIVE_DEMOTE",
            dedup_key=f"lc_dm_{i}",
            commit=False,
        )
        tf.would_have_r = Decimal("1.5000")

    # Seed over-filtering on BTCUSD#: 18 BLOCKED + 2 TAKEN = 90% block rate > 60% -> reverts newest LIVE (r_c2) to SHADOW
    for i in range(20):
        is_blk = i < 18
        record_trade_feature(
            db_session,
            symbol="BTCUSD#",
            mode="SWING",
            direction="BUY",
            source="BLOCKED" if is_blk else "PAPER",
            status="BLOCKED" if is_blk else "TAKEN",
            entry_price=90000.0 + i,
            sl=89000.0,
            tp1=91500.0,
            tp2=92500.0,
            entry_time_utc=now - timedelta(hours=25 - i),
            blocked_by_gate="LEARNED_RULE" if is_blk else None,
            blocked_by_rule_code="TEST_LC_CONTRA_B" if is_blk else None,
            realized_r=0.5 if not is_blk else None,
            dedup_key=f"lc_of_{i}",
            commit=False,
        )
    db_session.commit()

    # Verify contradiction detector BEFORE over-filtering reverts r_c2
    pre_contras = detect_live_rule_contradictions(db_session)
    assert any({c["rule_a"], c["rule_b"]} == {"TEST_LC_CONTRA_A", "TEST_LC_CONTRA_B"} for c in pre_contras)

    res = run_lifecycle_transitions(db_session, min_shadow_occurrences=20, max_block_rate_pct=60.0, seed=42)
    db_session.refresh(r_shadow)
    db_session.refresh(r_demote)
    db_session.refresh(r_c2)

    assert r_shadow.status == "LIVE"
    assert r_demote.status == "DEPRECATED"
    # Over-filtering rail MUST revert newest LIVE rule on BTCUSD# back to SHADOW and log alert
    assert r_c2.status == "SHADOW"
    assert any(a["symbol"] == "BTCUSD#" and a["alert"] == "over-filtering" for a in res["over_filtering_alerts"])
    ev = db_session.query(SystemHealthEvent).filter_by(component="LEARNING_ENGINE").first()
    assert ev is not None


def test_phase3_adaptive_risk_bounds_and_live_edge_gate(db_session):
    """Risk multiplier stays strictly in [0.25, 1.0]; live_edge_gate blocks LIVE AUTO until LCB > 0 or typed override."""
    # Bounds check across all regimes
    for exp, lo, hi, n in [
        (5.0, 3.0, 7.0, 200),
        (0.2, -0.1, 0.5, 50),
        (-0.2, -0.5, 0.1, 50),
        (-1.5, -2.0, -1.0, 50),
        (0.8, 0.1, 1.5, 5),
    ]:
        mult, _ = compute_adaptive_risk_multiplier(exp, lo, hi, n, min_trades=15)
        assert 0.25 <= mult <= 1.00, f"Risk multiplier {mult} escaped [0.25, 1.00]"

    # Clear features -> 0 trades => no proven edge => LIVE AUTO blocked, DEMO AUTO allowed
    db_session.query(TradeFeature).delete(synchronize_session=False)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    st.live_edge_gate_enabled = True
    st.live_edge_gate_override_until_utc = None
    db_session.commit()

    chk_demo = check_live_edge_gate(db_session, account_type="DEMO", execution_mode="AUTO")
    assert chk_demo["allowed"] is True

    chk_live = check_live_edge_gate(db_session, account_type="LIVE", execution_mode="AUTO")
    assert chk_live["allowed"] is False
    assert chk_live["status_code"] == "LIVE_EDGE_GATE_BLOCKED"
    assert "No proven edge" in chk_live["edge_summary"]["banner"]

    # Wrong confirmation text rejected
    ok_bad, _, _ = record_live_edge_gate_override(db_session, confirmation_text="YES", reason="test")
    assert ok_bad is False

    # Exact typed confirmation phrase opens override
    ok_good, _, _ = record_live_edge_gate_override(
        db_session, confirmation_text=LIVE_EDGE_OVERRIDE_PHRASE, reason="Controlled micro live test", duration_hours=12
    )
    assert ok_good is True
    chk_live_after = check_live_edge_gate(db_session, account_type="LIVE", execution_mode="AUTO")
    assert chk_live_after["allowed"] is True
    assert chk_live_after["override_active"] is True

    # Reset override for downstream tests
    st.live_edge_gate_override_until_utc = None
    db_session.commit()


def test_phase3_walk_forward_param_optimizer_and_lessons_memory(db_session):
    """Walk-forward optimizer enforces whitelist & neighbor stability; lessons memory caps K<=8 and retrieves <=3 neighbors."""
    # Reject non-whitelisted param
    bad = run_anchored_walk_forward_optimization(
        symbol="GOLD#",
        mode="SCALP",
        records=[{"r": 0.2}] * 60,
        param_grid={"illegal_param": [1.0, 2.0]},
        baseline_params={"sl_atr_mult": 1.2},
        evaluator=lambda recs, p: {"expectancy_r": 0.1, "trades": len(recs)},
    )
    assert bad["approved_for_shadow"] is False

    # Smooth unimodal hill around sl_atr_mult = 1.6 where neighbors (1.4, 1.8) are also positive
    records = [{"idx": i} for i in range(90)]

    def smooth_eval(recs, params):
        x = float(params["sl_atr_mult"])
        exp = 0.50 - 0.5 * ((x - 1.6) ** 2)
        return {"expectancy_r": exp, "trades": len(recs)}

    wf = run_anchored_walk_forward_optimization(
        symbol="GOLD#",
        mode="SCALP",
        records=records,
        param_grid={"sl_atr_mult": [1.0, 1.2, 1.4, 1.6, 1.8, 2.0]},
        baseline_params={"sl_atr_mult": 1.0},
        evaluator=smooth_eval,
        db=db_session,
    )
    assert wf["approved_for_shadow"] is True
    assert wf["status"] == "SHADOW"
    assert wf["selected_params"]["sl_atr_mult"] == 1.6
    ps = db_session.query(ParamSet).filter_by(id=wf["param_set_id"]).first()
    assert ps is not None and ps.status == "SHADOW"

    # Lessons memory sync + prompt retrieval
    sync_lessons_from_rules(db_session)
    ctx = get_prompt_learning_context(
        db_session,
        symbol="GOLD#",
        mode="SCALP",
        current_features={"entry_hour_utc": 10, "weekday": 1, "atr_percentile": 50.0, "spread_pct_of_sl": 10.0},
        max_lessons=8,
        max_neighbors=3,
    )
    assert len(ctx["lessons"]) <= 8
    assert len(ctx["similar_trades"]) <= 3


def test_phase3_nightly_job_idempotent_and_learning_api(db_session):
    """Idempotent nightly learning job writes LearningRun; authenticated /api/learning/* endpoints work cleanly."""
    from fastapi.testclient import TestClient
    from backend.app.api.server import app

    r1 = run_learning_cycle(db_session, seed=42)
    r2 = run_learning_cycle(db_session, seed=42)
    assert r1["status"] == "COMPLETED"
    assert r2["status"] == "COMPLETED"
    assert r1["run_id"] != r2["run_id"]
    assert db_session.query(LearningRun).count() >= 2

    client = TestClient(app)
    # Unauthenticated request MUST be rejected (Invariant #11)
    assert client.get("/api/learning/overview").status_code == 401

    headers = {"Authorization": f"Bearer {ensure_api_auth_token()}"}
    assert client.get("/api/learning/overview", headers=headers).status_code == 200
    assert client.get("/api/learning/scorecards", headers=headers).status_code == 200
    assert client.get("/api/learning/rules", headers=headers).status_code == 200
    assert client.get("/api/learning/blocked-outcomes", headers=headers).status_code == 200
    assert client.get("/api/learning/runs", headers=headers).status_code == 200
    assert client.get("/api/learning/param-sets", headers=headers).status_code == 200
    csv_resp = client.get("/api/learning/features/export", headers=headers)
    assert csv_resp.status_code == 200
    assert "schema_version" in csv_resp.text
