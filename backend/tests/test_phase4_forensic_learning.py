"""Phase 4 AI Forensic Learning Engine Verification Tests (Gate 4).

Verifies:
1. 18-category mistake taxonomy + strict pre-entry leakage guard (post-entry fields rejected).
2. Strict code-defined rule whitelist (arbitrary fields, invalid actions, raw code rejected).
3. Strengthened shadow validation thresholds (min supporting losses, >= 85% winners preserved,
   Net R & PF improvement, OOS non-degradation, CANDIDATE vs LIVE lifecycle).
4. Promoted LIVE rule blocks matching setups in BOTH live gate chain AND PIPELINE_REPLAY backtests,
   logging rule_code and incrementing trigger_count.
5. TradeAutopsy persistence for live & backtest losses + REST endpoints (/api/ai/autopsies/*).
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.config import settings
from backend.app.db.models import BacktestRun, LearnedPairRule, TradeAutopsy, TradeLedger
from backend.app.db.session import auto_bootstrap_database, get_engine, init_db
from backend.app.ai_brain.forensic_learner import (
    MISTAKE_TAXONOMY,
    assert_no_post_entry_leakage,
    describe_trade_outcome,
    forensic_learner,
    judge_avoidability_and_propose_rule,
    validate_whitelisted_rule,
)
from backend.app.strategy_lab.backtester import StrategyBacktester
from backend.app.strategy_lab.xm_fee_model import XMFeeEngine

TEST_DB_NAME = "xm_trading_v2_test"


@pytest.fixture(scope="module")
def db_session():
    auto_bootstrap_database(TEST_DB_NAME)
    test_uri = (
        f"mysql+pymysql://{settings.MYSQL_USER}:{settings.MYSQL_PASSWORD}"
        f"@{settings.MYSQL_HOST}:{settings.MYSQL_PORT}/{TEST_DB_NAME}?charset=utf8mb4"
    )
    eng = get_engine(test_uri)
    init_db(bind_engine=eng)
    Session = sessionmaker(bind=eng)
    session = Session()
    yield session
    session.close()
    eng.dispose()


def test_41_autopsy_leakage_guard_and_taxonomy():
    """Verify exact 18 mistake categories and strict pre-entry leakage guard."""
    assert len(MISTAKE_TAXONOMY) == 18
    assert "AGAINST_HTF_BIAS" in MISTAKE_TAXONOMY
    assert "UNAVOIDABLE_VARIANCE" in MISTAKE_TAXONOMY

    # Injecting ANY post-entry key into avoidability/rule judgment MUST raise LEAKAGE_GUARD_VIOLATION
    for forbidden_key in ("exit_price", "net_pnl_usd", "r_multiple", "mae_r", "mfe_r", "tp1_hit_after_sl"):
        bad_pkt = {
            "symbol": "GOLD#",
            "mode": "SCALP",
            "direction": "BUY",
            "htf_bias_conflict": True,
            forbidden_key: -1.0,
        }
        with pytest.raises(ValueError, match="LEAKAGE_GUARD_VIOLATION"):
            judge_avoidability_and_propose_rule(bad_pkt)

    # Pure pre-entry packets classify cleanly into taxonomy
    res_htf = judge_avoidability_and_propose_rule({
        "symbol": "GOLD#",
        "mode": "SCALP",
        "direction": "BUY",
        "htf_bias_consensus": "BEARISH",
        "htf_bias_conflict": True,
        "session": "LONDON_OPEN",
        "minutes_to_news": 180.0,
        "spread_pct_of_sl": 4.0,
        "adr_used_pct": 40.0,
        "dealing_range_pct": 50.0,
        "m15_swing_distance_r": 1.6,
    })
    assert res_htf["mistake_category"] == "AGAINST_HTF_BIAS"
    assert res_htf["avoidable_at_entry"] is True
    assert res_htf["proposed_condition"]["field"] == "htf_bias_conflict"

    res_adr = judge_avoidability_and_propose_rule({
        "symbol": "GOLD#",
        "mode": "SCALP",
        "direction": "BUY",
        "htf_bias_conflict": False,
        "session": "NY_OVERLAP",
        "minutes_to_news": 240.0,
        "spread_pct_of_sl": 5.0,
        "adr_used_pct": 92.0,
        "dealing_range_pct": 60.0,
        "m15_swing_distance_r": 1.5,
    })
    assert res_adr["mistake_category"] == "OVEREXTENSION_ADR"
    assert res_adr["proposed_condition"]["field"] == "adr_used_pct"

    # Post-entry packet is strictly for outcome description only
    summary = describe_trade_outcome({
        "exit_reason": "SL_HIT",
        "net_pnl_usd": -25.0,
        "r_multiple": -1.0,
        "mae_r": 1.05,
        "mfe_r": 0.35,
        "time_to_sl_minutes": 18.0,
        "tp1_hit_after_sl": True,
    })
    assert "SL_HIT" in summary
    assert "TP1 level was reached after stop-out" in summary


def test_42_whitelisted_rule_validation():
    """Verify strict whitelist accepts valid rules and rejects arbitrary fields, actions, or code."""
    ok, _ = validate_whitelisted_rule(
        {"field": "spread_pct_of_sl", "op": ">=", "value": 15.0},
        {"action": "BLOCK", "reason": "Spread too wide"},
    )
    assert ok is True

    # Unknown field rejected
    ok_f, msg_f = validate_whitelisted_rule(
        {"field": "arbitrary_unknown_metric", "op": ">", "value": 10},
        {"action": "BLOCK"},
    )
    assert ok_f is False
    assert "ALLOWED_RULE_FIELDS" in msg_f

    # Unknown action rejected
    ok_a, msg_a = validate_whitelisted_rule(
        {"field": "session", "op": "==", "value": "OFF_HOURS"},
        {"action": "RUN_CUSTOM_PYTHON"},
    )
    assert ok_a is False
    assert "ALLOWED_RULE_ACTIONS" in msg_a

    # Raw code injection rejected
    ok_c, msg_c = validate_whitelisted_rule(
        {"field": "session", "op": "==", "value": "__import__('os').system('id')"},
        {"action": "BLOCK"},
    )
    assert ok_c is False
    assert "Forbidden" in msg_c


def test_43_shadow_validation_thresholds_and_promotion(db_session):
    """Verify strengthened shadow validation requires >=3 losses, >=85% winners kept, and non-degrading OOS."""
    db_session.query(TradeLedger).filter_by(symbol="GBPUSD#").delete()
    db_session.query(BacktestRun).filter_by(symbol="GBPUSD#").delete()
    db_session.query(LearnedPairRule).filter_by(symbol="GBPUSD#").delete()
    db_session.commit()

    base_day = datetime(2026, 4, 7, 0, 0, tzinfo=timezone.utc)
    # Seed 6 winners during LONDON_OPEN (08:00 UTC) and 4 losses during OFF_HOURS (22:30 UTC)
    for i in range(10):
        is_loss = i in (1, 4, 7, 9)  # spread across IS (first 7) AND OOS (last 3)
        open_dt = (base_day + timedelta(days=i)).replace(hour=22 if is_loss else 8, minute=30)
        tr = TradeLedger(
            account_type="DEMO",
            position_id=770000 + i,
            order_ticket=770000 + i,
            symbol="GBPUSD#",
            magic_number=1001,
            mode="SCALP",
            direction="BUY",
            status="CLOSED",
            lots=Decimal("0.05"),
            initial_lots=Decimal("0.05"),
            entry_price=Decimal("1.2700"),
            sl=Decimal("1.2680"),
            initial_sl=Decimal("1.2680"),
            tp1=Decimal("1.2730"),
            tp2=Decimal("1.2750"),
            exit_price=Decimal("1.2680") if is_loss else Decimal("1.2730"),
            net_pnl=Decimal("-20.00") if is_loss else Decimal("30.00"),
            r_multiple=Decimal("-1.00") if is_loss else Decimal("1.50"),
            exit_reason="SL_HIT" if is_loss else "TP_HIT",
            opened_at_utc=open_dt,
            closed_at_utc=open_dt + timedelta(minutes=30),
        )
        db_session.add(tr)
    db_session.commit()

    # 1. Good rule: block OFF_HOURS -> avoids 4 losses (>=3), preserves 100% winners, improves IS & OOS
    good_rule = LearnedPairRule(
        rule_code="TEST_GBP_BLOCK_OFFHOURS",
        symbol="GBPUSD#",
        mode="SCALP",
        status="CANDIDATE",
        condition_json=json.dumps({"field": "session", "op": "==", "value": "OFF_HOURS"}),
        action_json=json.dumps({"action": "BLOCK", "reason": "Avoid off-hours losses"}),
    )
    db_session.add(good_rule)
    db_session.commit()

    promoted, imp, reason = forensic_learner.validate_candidate_rule_shadow(
        good_rule, db_session, min_supporting_losses=3, min_winners_preserved_pct=85.0,
        min_history_trades=10,
    )
    assert promoted is True, reason
    assert float(good_rule.winners_preserved_pct) == 100.0
    assert float(good_rule.net_r_delta) > 0

    # 2. Overfitted rule: blocks LONDON_OPEN -> cuts all 6 winners -> MUST FAIL
    bad_rule = LearnedPairRule(
        rule_code="TEST_GBP_OVERFIT_LONDON",
        symbol="GBPUSD#",
        mode="SCALP",
        status="CANDIDATE",
        condition_json=json.dumps({"field": "session", "op": "==", "value": "LONDON_OPEN"}),
        action_json=json.dumps({"action": "BLOCK", "reason": "Bad overfit rule"}),
    )
    db_session.add(bad_rule)
    db_session.commit()

    prom_bad, _, reason_bad = forensic_learner.validate_candidate_rule_shadow(
        bad_rule, db_session, min_supporting_losses=0, min_winners_preserved_pct=85.0
    )
    assert prom_bad is False
    assert "overfitted" in reason_bad.lower() or "supporting" in reason_bad.lower()

    # 3. Insufficient supporting losses (< 5 required) -> MUST STAY CANDIDATE
    prom_few, _, reason_few = forensic_learner.validate_candidate_rule_shadow(
        good_rule, db_session, min_supporting_losses=5, min_winners_preserved_pct=85.0
    )
    assert prom_few is False
    assert "supporting loss" in reason_few.lower()

    # 4. Default sample-size gate: the same 10-trade history must NOT auto-promote (min_history_trades=20)
    prom_small, _, reason_small = forensic_learner.validate_candidate_rule_shadow(
        good_rule, db_session, min_supporting_losses=3, min_winners_preserved_pct=85.0
    )
    assert prom_small is False
    assert "too small a sample" in reason_small.lower()


def test_44_promoted_rule_blocks_live_and_pipeline_replay(db_session):
    """A promoted LIVE rule must block matching setups in BOTH live gate chain and PIPELINE_REPLAY."""
    db_session.query(LearnedPairRule).filter_by(symbol="AUDUSD#").delete()
    db_session.commit()

    rule = LearnedPairRule(
        rule_code="LIVE_AUD_BLOCK_WIDE_SPREAD",
        symbol="AUDUSD#",
        mode="SCALP",
        status="LIVE",
        condition_json=json.dumps({"field": "spread_pct_of_sl", "op": ">=", "value": 1.0}),
        action_json=json.dumps({"action": "BLOCK", "reason": "Test wide spread rule"}),
        trigger_count=0,
    )
    db_session.add(rule)
    db_session.commit()

    # 1. Live gate chain enforcement + trigger_count increment
    blocked, reason = forensic_learner.check_live_rules_filter(
        symbol="AUDUSD#",
        mode="SCALP",
        direction="BUY",
        db=db_session,
        context={"spread_pct_of_sl": 5.0, "session": "LONDON_OPEN"},
    )
    assert blocked is True
    assert "LIVE_AUD_BLOCK_WIDE_SPREAD" in (reason or "")
    db_session.refresh(rule)
    assert rule.trigger_count == 1

    # Non-matching context passes cleanly
    blocked_ok, _ = forensic_learner.check_live_rules_filter(
        symbol="AUDUSD#",
        mode="SCALP",
        direction="BUY",
        db=db_session,
        context={"spread_pct_of_sl": 0.2, "session": "LONDON_OPEN"},
    )
    assert blocked_ok is False

    # 2. PIPELINE_REPLAY enforcement on the EXACT same LIVE rule
    t0 = datetime(2026, 3, 3, 8, 0, tzinfo=timezone.utc)
    rows = []
    p = 0.6500
    for i in range(60):
        o = p
        c = p + (0.0005 if i % 3 != 0 else -0.0002)
        rows.append({
            "time": t0 + timedelta(minutes=15 * i),
            "open": round(o, 5),
            "high": round(max(o, c) + 0.0003, 5),
            "low": round(min(o, c) - 0.0003, 5),
            "close": round(c, 5),
            "tick_volume": 200,
            "spread": 12,  # 0.00012 / 0.0010 SL = 12% >= 1.0% -> triggers LIVE rule!
        })
        p = c
    df = pd.DataFrame(rows)

    strat = """
DEFAULT_PARAMS = {}
def evaluate(df, params):
    if len(df) % 10 != 0:
        return None
    c = float(df["close"].iloc[-1])
    return {"signal": "BUY", "mode": "SCALP", "entry": c, "sl": round(c - 0.0010, 5), "tp1": round(c + 0.0015, 5), "tp2": round(c + 0.0025, 5), "reason": "test"}
"""
    bt = StrategyBacktester(fee_engine=XMFeeEngine(session=db_session), session=db_session)
    res = bt.run_backtest(
        strategy_code=strat,
        symbol="AUDUSD#",
        df=df,
        timeframe="M15",
        test_mode="PIPELINE_REPLAY",
        combine_mode="STRATEGY_AS_TRIGGER",
        gate_config={
            "session_matrix": False,
            "news_blackout": False,
            "spread_filter": False,
            "geometry_rr": False,
            "htf_lock": False,
            "friday_gap": False,
            "learned_rules": True,
        },
        save_to_db=False,
    )
    assert res["total_trades"] == 0
    assert res["gate_rejections"].get("LEARNED_RULE", 0) >= 1

    # Clean up rule so other tests aren't affected
    db_session.delete(rule)
    db_session.commit()


def test_45_backtest_loss_autopsies_and_rest_api(db_session):
    """Verify analyzing losing backtest trades creates TradeAutopsy rows and REST API responds cleanly."""
    init_db()
    from backend.app.api.server import app
    client = TestClient(app, headers={"Authorization": f"Bearer {ensure_api_auth_token()}"})

    # Seed a BacktestRun with 2 losing trades into primary DB via SessionLocal (what REST uses)
    from backend.app.db.session import SessionLocal
    with SessionLocal() as live_db:
        run = BacktestRun(
            symbol="GOLD#",
            timeframe="M15",
            test_mode="PIPELINE_REPLAY",
            combine_mode="STRATEGY_AS_TRIGGER",
            total_trades=2,
            win_rate_pct=Decimal("0.00"),
            net_pnl_usd=Decimal("-40.00"),
            trades_json=json.dumps([
                {
                    "trade_id": 1, "symbol": "GOLD#", "direction": "BUY", "mode": "SCALP",
                    "entry_price": 2650.0, "sl": 2646.0, "tp1": 2656.0, "tp2": 2660.0,
                    "exit_price": 2646.0, "net_pnl": -20.0, "r_multiple": -1.0,
                    "mae_r": 1.0, "mfe_r": 0.2, "exit_reason": "SL_HIT", "hold_minutes": 15.0,
                    "htf_bias": "BEARISH", "session_tag": "LONDON_OPEN", "spread_points": 20,
                    "adr_used_pct": 40.0, "dealing_range_pct": 55.0, "entry_time": "2026-03-03T09:00:00+00:00",
                },
                {
                    "trade_id": 2, "symbol": "GOLD#", "direction": "BUY", "mode": "SCALP",
                    "entry_price": 2655.0, "sl": 2651.0, "tp1": 2661.0, "tp2": 2665.0,
                    "exit_price": 2651.0, "net_pnl": -20.0, "r_multiple": -1.0,
                    "mae_r": 1.0, "mfe_r": 0.1, "exit_reason": "SL_HIT", "hold_minutes": 10.0,
                    "htf_bias": "BULLISH", "session_tag": "NY_OVERLAP", "spread_points": 20,
                    "adr_used_pct": 92.0, "dealing_range_pct": 60.0, "entry_time": "2026-03-03T14:00:00+00:00",
                },
            ]),
        )
        live_db.add(run)
        live_db.commit()
        live_db.refresh(run)
        run_id = run.id

    res_an = client.post(f"/api/ai/autopsies/analyze-backtest/{run_id}")
    assert res_an.status_code == 200
    body = res_an.json()
    assert body["autopsies_created"] == 2
    cats = {a["mistake_category"] for a in body["autopsies"]}
    assert "AGAINST_HTF_BIAS" in cats
    assert "OVEREXTENSION_ADR" in cats

    res_list = client.get("/api/ai/autopsies?symbol=GOLD#&source=BACKTEST")
    assert res_list.status_code == 200
    data = res_list.json()
    assert data["count"] >= 2
    assert len(data["taxonomy"]) == 18
    assert isinstance(data["mistake_breakdown"], dict)

    # Whitelist rejection via REST API returns 400
    res_bad_rule = client.post(
        "/api/ai/rules/validate-candidate",
        json={
            "rule_code": "BAD_WHITELIST_TEST",
            "symbol": "GOLD#",
            "mode": "SCALP",
            "condition_json": {"field": "evil_field", "op": "==", "value": "x"},
            "action_json": {"action": "BLOCK"},
        },
    )
    assert res_bad_rule.status_code == 400
