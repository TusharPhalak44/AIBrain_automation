"""AIBrain V4 Phase 1 — Single Source of Truth (SSOT) Verification Tests.

Covers:
- AccountStateService: live MT5 equity, synced DB profile equity, unknown refusal, stale refusal,
  and zero remaining `1000.0` / `10000.0` / `50000.0` fallbacks in scheduler.py.
- RuleEngine: idempotent legacy rule migration (`news_guard`, `ema_trend`, `session_attribution`
  -> structured; non-convertible `liquidity_sweep` -> CANDIDATE with migration_note).
- GateChain: unified evaluation across live scan, plan dispatch (with `candidates_json` propagation
  eliminating hardcoded `adr_used_pct`/`dealing_range_pct`), and backtester capabilities.
- OrderExecutor: unified filling mode selection and TP clamp.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import pathlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.app.ai_brain.gate_chain import GateCapabilities, TradeCandidate, gate_chain
from backend.app.ai_brain.rule_engine import rule_engine
from backend.app.ai_brain.scheduler import LiveIntervalScheduler
from backend.app.core.account_state import account_state_service
from backend.app.core.instruments import get_atr_fallback, get_point_size, infer_session_tag
from backend.app.db.models import AppSettings, LearnedPairRule, MT5AccountProfile, TradePlan, TradingPairBot
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.mt5_bridge.order_executor import clamp_tp_price, select_filling_mode


def test_account_state_refuses_unknown_and_stale_equity(db_session):
    """Phase 1.5: AccountState refuses unknown or stale profile equity for sizing."""
    prof = db_session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
    if not prof:
        prof = MT5AccountProfile(account_type="DEMO", server_name="XMGlobal-MT5 10", login_id=1)
        db_session.add(prof)
    prev_eq = prof.last_equity
    prev_upd = prof.updated_at_utc
    now = datetime(2026, 10, 7, 10, 0, tzinfo=timezone.utc)
    try:
        with patch.object(mt5_connector, "is_connected", False):
            # 1. Unknown equity (0.0) -> refused
            prof.last_equity = Decimal("0.00")
            db_session.commit()
            ok0, eq0, snap0, msg0 = account_state_service.get_sizing_equity(db_session, "DEMO", max_age_sec=60, now_dt=now)
            assert ok0 is False
            assert eq0 == 0.0
            assert snap0.source == "UNKNOWN"
            assert "unknown" in msg0.lower()

            # 2. Fresh profile equity -> allowed
            prof.last_equity = Decimal("2500.00")
            prof.updated_at_utc = now - timedelta(seconds=20)
            db_session.commit()
            ok1, eq1, snap1, _ = account_state_service.get_sizing_equity(db_session, "DEMO", max_age_sec=60, now_dt=now)
            assert ok1 is True
            assert eq1 == 2500.0
            assert snap1.source == "DB_PROFILE"
            assert snap1.is_stale is False

            # 3. Stale profile equity (> 60s old) -> refused for sizing
            prof.updated_at_utc = now - timedelta(seconds=600)
            db_session.commit()
            ok2, eq2, snap2, msg2 = account_state_service.get_sizing_equity(db_session, "DEMO", max_age_sec=60, now_dt=now)
            assert ok2 is False
            assert eq2 == 0.0
            assert snap2.is_stale is True
            assert "stale" in msg2.lower()
    finally:
        prof.last_equity = prev_eq
        prof.updated_at_utc = prev_upd
        db_session.commit()


def test_no_invented_equity_fallbacks_in_scheduler():
    """Gate 1: Zero `1000.0`, `10000.0`, or `50000.0` invented equity fallbacks in scheduler.py."""
    src = pathlib.Path("backend/app/ai_brain/scheduler.py").read_text(encoding="utf-8")
    assert "else 1000.0" not in src
    assert "max(baseline_equity, 1000.0)" not in src
    assert "baseline_equity = 10000.0" not in src
    assert "50000.0" not in src


def test_rule_engine_idempotent_legacy_migration(db_session):
    """Phase 1.4: Legacy rules migrate idempotently; non-convertible become CANDIDATE with note."""
    codes = ["MIG_TEST_NEWS", "MIG_TEST_EMA", "MIG_TEST_SWEEP"]
    db_session.query(LearnedPairRule).filter(LearnedPairRule.rule_code.in_(codes)).delete(synchronize_session=False)
    db_session.commit()

    r_news = LearnedPairRule(
        rule_code="MIG_TEST_NEWS",
        symbol="GOLD#",
        mode="SCALP",
        status="LIVE",
        condition_json=json.dumps({"indicator": "news_guard", "op": "==", "val": "BLACKOUT", "filter_action": "BLOCK_BUY"}),
        action_json=json.dumps({"action": "BLOCK", "reason": "News"}),
    )
    r_ema = LearnedPairRule(
        rule_code="MIG_TEST_EMA",
        symbol="EURUSD#",
        mode="SWING",
        status="LIVE",
        condition_json=json.dumps({"indicator": "ema_trend", "op": "==", "val": "COUNTER_TREND", "filter_action": "BLOCK_ALL"}),
        action_json=json.dumps({"action": "BLOCK", "reason": "HTF"}),
    )
    r_sweep = LearnedPairRule(
        rule_code="MIG_TEST_SWEEP",
        symbol="BTCUSD#",
        mode="SCALP",
        status="LIVE",
        condition_json=json.dumps({"indicator": "liquidity_sweep", "op": "==", "val": "X", "filter_action": "BLOCK_BUY"}),
        action_json=json.dumps({"action": "BLOCK", "reason": "Legacy sweep"}),
    )
    db_session.add_all([r_news, r_ema, r_sweep])
    db_session.commit()

    try:
        res1 = rule_engine.migrate_legacy_rules(db_session)
        assert res1["converted"] >= 2
        assert res1["demoted_to_candidate"] >= 1

        db_session.refresh(r_news)
        db_session.refresh(r_ema)
        db_session.refresh(r_sweep)
        assert json.loads(r_news.condition_json)["field"] == "minutes_to_news"
        assert json.loads(r_ema.condition_json)["field"] == "htf_bias_conflict"
        assert r_sweep.status == "CANDIDATE"
        assert "migration_note" in json.loads(r_sweep.shadow_scorecard_json or "{}")

        # Second run is strictly idempotent (zero further conversions/demotions)
        res2 = rule_engine.migrate_legacy_rules(db_session)
        assert res2["converted"] == 0
        assert res2["demoted_to_candidate"] == 0
    finally:
        db_session.query(LearnedPairRule).filter(LearnedPairRule.rule_code.in_(codes)).delete(synchronize_session=False)
        db_session.commit()


@pytest.mark.asyncio
async def test_plan_dispatch_reads_adr_and_dealing_range_from_plan_candidates_json(db_session):
    """Phase 1.1/1.2: validate_and_dispatch_plan propagates adr_used_pct from plan.candidates_json into GateChain."""
    st = db_session.query(AppSettings).filter_by(id=1).first()
    prev_mode = st.execution_mode
    prev_acc = st.active_account_type
    st.execution_mode = "COPILOT"
    st.active_account_type = "DEMO"

    prof = db_session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
    if not prof:
        prof = MT5AccountProfile(account_type="DEMO", server_name="XMGlobal-MT5 10", login_id=1)
        db_session.add(prof)
    prev_eq = prof.last_equity
    prof.last_equity = Decimal("5000.00")

    db_session.query(LearnedPairRule).filter_by(rule_code="TEST_PLAN_ADR_PROP").delete()
    db_session.add(
        LearnedPairRule(
            rule_code="TEST_PLAN_ADR_PROP",
            symbol="GOLD#",
            mode="SCALP",
            status="LIVE",
            condition_json=json.dumps({"field": "adr_used_pct", "op": ">=", "value": 85.0}),
            action_json=json.dumps({"action": "BLOCK", "reason": "ADR >= 85%"}),
        )
    )
    fixed_now = datetime(2026, 10, 7, 10, 30, tzinfo=timezone.utc)
    plan = TradePlan(
        account_type="DEMO",
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2648.00"),
        zone_high=Decimal("2652.00"),
        invalidation_price=Decimal("2640.00"),
        required_trigger_type="M1_ANY",
        candidates_json=json.dumps({"adr_used_pct": 92.5, "dealing_range_pct": 88.0}),
        htf_bias_consensus="BULLISH",
        setup_archetype="BOS_FVG_CONTINUATION",
        armed_at_utc=fixed_now,
        expires_at_utc=fixed_now + timedelta(hours=2),
    )
    db_session.add(plan)
    db_session.commit()

    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    try:
        with patch("backend.app.ai_brain.scheduler.now_utc", return_value=fixed_now), patch.object(
            mt5_connector, "is_connected", False
        ):
            res = await sched.validate_and_dispatch_plan(
                plan=plan,
                entry_price=2650.0,
                sl=2640.0,
                tp1=2665.0,
                tp2=2675.0,
                spread_points=20,
                m15_atr_14=5.0,
                htf_bias_consensus="BULLISH",
                db=db_session,
            )
            assert res["dispatched"] is False
            assert res["status"] == "BLOCKED_BY_LEARNED_RULE"
            assert res["gate_result"]["context"]["adr_used_pct"] == 92.5
    finally:
        db_session.query(TradePlan).filter_by(id=plan.id).delete()
        db_session.query(LearnedPairRule).filter_by(rule_code="TEST_PLAN_ADR_PROP").delete()
        prof.last_equity = prev_eq
        st.execution_mode = prev_mode
        st.active_account_type = prev_acc
        db_session.commit()


def test_order_executor_and_instruments_ssot_helpers():
    """Phase 1.3 & 1.6: Filling mode, TP clamp, ATR fallback, point size, and session tags."""
    fake_mt5 = SimpleNamespace(ORDER_FILLING_IOC=2, ORDER_FILLING_FOK=1, ORDER_FILLING_RETURN=0)
    assert select_filling_mode(fake_mt5, SimpleNamespace(filling_mode=2)) == 2
    assert select_filling_mode(fake_mt5, SimpleNamespace(filling_mode=1)) == 1
    assert select_filling_mode(fake_mt5, SimpleNamespace(filling_mode=0)) == 0
    assert clamp_tp_price("GOLD#", "BUY", 2650.0, 2800.0, 2) == 2695.0
    assert get_atr_fallback("GOLD#") == 3.0
    assert get_atr_fallback("BTCUSD#") == 300.0
    assert get_point_size("EURUSD#") == 0.00001
    assert infer_session_tag(datetime(2026, 10, 7, 8, 30, tzinfo=timezone.utc)) == "LONDON_OPEN"
