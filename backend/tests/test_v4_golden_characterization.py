"""AIBrain V4 Phase 0.3 — Characterization (Golden) Tests.

Freezes the exact pre-refactor outputs of:
1. Backtester live-pipeline gate chain (`StrategyBacktester._evaluate_live_pipeline_gates`).
2. Plan dispatch gate chain (`scheduler.validate_and_dispatch_plan`).
3. Lot sizing (`risk_engine.calculate_lot_size`).
4. Rule filtering (`forensic_learner.check_live_rules_filter` & `evaluate_condition_against_context`).
5. MT5 order request construction (`scheduler._dispatch_auto_order` MARKET, LIMIT + TTL, TP clamp).

Phase 1 refactoring (GateChain, OrderExecutor, RuleEngine, AccountState, instruments SSOT)
must keep these golden tests green with identical semantics.
"""

from datetime import datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.ai_brain.forensic_learner import (
    evaluate_condition_against_context,
    forensic_learner,
)
from backend.app.ai_brain.scheduler import LiveIntervalScheduler, _LIMIT_TTL_MIN_SCALP
from backend.app.core.risk_engine import risk_engine
from backend.app.db.models import (
    AppSettings,
    GeminiAnalysisReport,
    LearnedPairRule,
    MT5AccountProfile,
    TradeLedger,
    TradePlan,
    TradingPairBot,
)
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.strategy_lab.backtester import StrategyBacktester
from backend.app.strategy_lab.xm_fee_model import xm_fee_engine


# =============================================================================
# 1. GOLDEN LOT SIZING TESTS
# =============================================================================

@pytest.mark.parametrize(
    "kwargs,expected_ok,expected_lots",
    [
        # Standard GOLD#: $5,000 equity, 0.50% risk ($25), SL dist $5.00, tick_size=0.01, tick_value=1.0 -> $500/lot -> 0.05 lots
        (
            dict(
                equity=5000.0,
                risk_pct=0.50,
                entry_price=2650.0,
                sl_price=2645.0,
                contract_size=100.0,
                tick_size=0.01,
                tick_value=1.0,
                volume_min=0.01,
                volume_step=0.01,
                max_dollar_risk=50.0,
            ),
            True,
            0.05,
        ),
        # Hard $50 dollar-risk cap kicks in: $50,000 equity, 1.0% would be $500 -> capped at $50 -> 0.10 lots on $5 SL
        (
            dict(
                equity=50000.0,
                risk_pct=1.00,
                entry_price=2650.0,
                sl_price=2645.0,
                contract_size=100.0,
                tick_size=0.01,
                tick_value=1.0,
                volume_min=0.01,
                volume_step=0.01,
                max_dollar_risk=50.0,
            ),
            True,
            0.10,
        ),
        # Micro account ($100 equity, 0.50% = $0.50, min lot 0.01 risks $4.00 = 4.0% <= 5.0% micro max -> allowed at 0.01)
        (
            dict(
                equity=100.0,
                risk_pct=0.50,
                entry_price=2650.0,
                sl_price=2646.0,
                contract_size=100.0,
                tick_size=0.01,
                tick_value=1.0,
                volume_min=0.01,
                volume_step=0.01,
                max_dollar_risk=50.0,
                micro_account_equity_threshold=250.0,
                micro_account_max_risk_pct=5.0,
            ),
            True,
            0.01,
        ),
        # Micro account blown beyond 5% on 0.01 lot ($100 equity, $10 SL -> $10 = 10% > 5%) -> rejected
        (
            dict(
                equity=100.0,
                risk_pct=0.50,
                entry_price=2650.0,
                sl_price=2640.0,
                contract_size=100.0,
                tick_size=0.01,
                tick_value=1.0,
                volume_min=0.01,
                volume_step=0.01,
                max_dollar_risk=50.0,
                micro_account_equity_threshold=250.0,
                micro_account_max_risk_pct=5.0,
            ),
            False,
            0.0,
        ),
        # Zero equity -> rejected
        (
            dict(
                equity=0.0,
                risk_pct=0.50,
                entry_price=2650.0,
                sl_price=2645.0,
                contract_size=100.0,
                tick_size=0.01,
                tick_value=1.0,
                volume_min=0.01,
                volume_step=0.01,
            ),
            False,
            0.0,
        ),
        # EURUSD# standard: $2,000 equity, 1.0% ($20), SL 0.0020 (200 pts, IEEE-754 floor -> 0.09 lots)
        (
            dict(
                equity=2000.0,
                risk_pct=1.00,
                entry_price=1.10000,
                sl_price=1.09800,
                contract_size=100000.0,
                tick_size=0.00001,
                tick_value=1.0,
                volume_min=0.01,
                volume_step=0.01,
                max_dollar_risk=50.0,
            ),
            True,
            0.09,
        ),
    ],
)
def test_golden_lot_sizing(kwargs, expected_ok, expected_lots):
    ok, lots, _ = risk_engine.calculate_lot_size(**kwargs)
    assert ok is expected_ok
    assert lots == pytest.approx(expected_lots, abs=1e-6)


# =============================================================================
# 2. GOLDEN BACKTESTER LIVE-GATE CHAIN TESTS
# =============================================================================

def test_golden_backtester_gate_chain(db_session):
    """Freeze exact gate rejection codes & pass behavior in StrategyBacktester._evaluate_live_pipeline_gates."""
    bt = StrategyBacktester(session=db_session)
    gold_spec = xm_fee_engine.get_symbol_spec("GOLD#")
    base_dt = datetime(2026, 10, 7, 10, 0, tzinfo=timezone.utc)  # Wed 10:00 UTC (London open, active for GOLD#)
    gate_cfg = {
        "session_matrix": True,
        "news_blackout": True,
        "spread_filter": True,
        "geometry_rr": True,
        "htf_lock": True,
        "friday_gap": True,
        "learned_rules": False,
    }

    # Case A: Clean passing BUY on GOLD#
    rej = {}
    ok, gate, reason = bt._evaluate_live_pipeline_gates(
        symbol="GOLD#",
        direction="BUY",
        mode="SCALP",
        entry=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2675.0,
        bar_time_dt=base_dt,
        bar_spread_pts=25,
        m15_atr_14=5.0,
        htf_consensus="BULLISH",
        htf_bias="ONLY_BUY",
        spec=gold_spec,
        historical_news=[],
        gate_rejections=rej,
        gate_config=gate_cfg,
    )
    assert (ok, gate, reason) == (True, "OK", None)
    assert rej == {}

    # Case B: Toxic Asian session for GOLD# (03:00 UTC)
    rej = {}
    ok, gate, _ = bt._evaluate_live_pipeline_gates(
        symbol="GOLD#",
        direction="BUY",
        mode="SCALP",
        entry=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2675.0,
        bar_time_dt=datetime(2026, 10, 7, 3, 0, tzinfo=timezone.utc),
        bar_spread_pts=25,
        m15_atr_14=5.0,
        htf_consensus="BULLISH",
        htf_bias="ONLY_BUY",
        spec=gold_spec,
        historical_news=[],
        gate_rejections=rej,
        gate_config=gate_cfg,
    )
    assert (ok, gate) == (False, "SESSION_MATRIX")
    assert rej == {"SESSION_MATRIX": 1}

    # Case C: Spread exceeds GOLD# max (90 pts)
    rej = {}
    ok, gate, _ = bt._evaluate_live_pipeline_gates(
        symbol="GOLD#",
        direction="BUY",
        mode="SCALP",
        entry=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2675.0,
        bar_time_dt=base_dt,
        bar_spread_pts=150,
        m15_atr_14=5.0,
        htf_consensus="BULLISH",
        htf_bias="ONLY_BUY",
        spec=gold_spec,
        historical_news=[],
        gate_rejections=rej,
        gate_config=gate_cfg,
    )
    assert (ok, gate) == (False, "SPREAD_FILTER")

    # Case D: Zero-naked SL
    rej = {}
    ok, gate, _ = bt._evaluate_live_pipeline_gates(
        symbol="GOLD#",
        direction="BUY",
        mode="SCALP",
        entry=2650.0,
        sl=0.0,
        tp1=2665.0,
        tp2=2675.0,
        bar_time_dt=base_dt,
        bar_spread_pts=25,
        m15_atr_14=5.0,
        htf_consensus="BULLISH",
        htf_bias="ONLY_BUY",
        spec=gold_spec,
        historical_news=[],
        gate_rejections=rej,
        gate_config=gate_cfg,
    )
    assert (ok, gate) == (False, "ZERO_NAKED_SL")

    # Case E: Poor RR / tight SL fails GEOMETRY_RR
    rej = {}
    ok, gate, _ = bt._evaluate_live_pipeline_gates(
        symbol="GOLD#",
        direction="BUY",
        mode="SCALP",
        entry=2650.0,
        sl=2640.0,
        tp1=2653.0,
        tp2=2655.0,
        bar_time_dt=base_dt,
        bar_spread_pts=25,
        m15_atr_14=5.0,
        htf_consensus="BULLISH",
        htf_bias="ONLY_BUY",
        spec=gold_spec,
        historical_news=[],
        gate_rejections=rej,
        gate_config=gate_cfg,
    )
    assert (ok, gate) == (False, "GEOMETRY_RR")

    # Case F: HTF consensus NEUTRAL
    rej = {}
    ok, gate, _ = bt._evaluate_live_pipeline_gates(
        symbol="GOLD#",
        direction="BUY",
        mode="SCALP",
        entry=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2675.0,
        bar_time_dt=base_dt,
        bar_spread_pts=25,
        m15_atr_14=5.0,
        htf_consensus="NEUTRAL",
        htf_bias="NEUTRAL_WAIT",
        spec=gold_spec,
        historical_news=[],
        gate_rejections=rej,
        gate_config=gate_cfg,
    )
    assert (ok, gate) == (False, "HTF_CONSENSUS")

    # Case G: HTF counter-trend (SELL into ONLY_BUY)
    rej = {}
    ok, gate, _ = bt._evaluate_live_pipeline_gates(
        symbol="GOLD#",
        direction="SELL",
        mode="SCALP",
        entry=2650.0,
        sl=2660.0,
        tp1=2635.0,
        tp2=2625.0,
        bar_time_dt=base_dt,
        bar_spread_pts=25,
        m15_atr_14=5.0,
        htf_consensus="BULLISH",
        htf_bias="ONLY_BUY",
        spec=gold_spec,
        historical_news=[],
        gate_rejections=rej,
        gate_config=gate_cfg,
    )
    assert (ok, gate) == (False, "HTF_COUNTER_TREND")

    # Case H: Friday >18:30 UTC SWING blocked by FRIDAY_GAP_GUARD (when session matrix disabled)
    rej = {}
    ok, gate, _ = bt._evaluate_live_pipeline_gates(
        symbol="GOLD#",
        direction="BUY",
        mode="SWING",
        entry=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2675.0,
        bar_time_dt=datetime(2026, 10, 9, 19, 0, tzinfo=timezone.utc),  # Friday 19:00 UTC
        bar_spread_pts=25,
        m15_atr_14=5.0,
        htf_consensus="BULLISH",
        htf_bias="ONLY_BUY",
        spec=gold_spec,
        historical_news=[],
        gate_rejections=rej,
        gate_config={**gate_cfg, "session_matrix": False},
    )
    assert (ok, gate) == (False, "FRIDAY_GAP_GUARD")


# =============================================================================
# 3. GOLDEN PLAN DISPATCH GATE CHAIN TESTS
# =============================================================================

@pytest.mark.asyncio
async def test_golden_validate_and_dispatch_plan_statuses(db_session):
    """Freeze exact status outputs of scheduler.validate_and_dispatch_plan across gate outcomes."""
    st = db_session.query(AppSettings).filter_by(id=1).first()
    prev_mode = st.execution_mode
    prev_acc = st.active_account_type
    prev_paper = st.paper_trading_enabled
    st.active_account_type = "DEMO"
    st.execution_mode = "COPILOT"
    st.paper_trading_enabled = True

    prof = db_session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
    if not prof:
        prof = MT5AccountProfile(account_type="DEMO", server="XMGlobal-MT5 10", login_id=1, last_equity=Decimal("5000.00"))
        db_session.add(prof)
    prev_eq = prof.last_equity
    prof.last_equity = Decimal("5000.00")

    pair = db_session.query(TradingPairBot).filter_by(symbol="GOLD#").first()
    if not pair:
        pair = TradingPairBot(
            symbol="GOLD#",
            asset_class="COMMODITIES",
            digits=2,
            contract_size=Decimal("100.0"),
            tick_size=Decimal("0.01"),
            tick_value=Decimal("1.0"),
            volume_min=Decimal("0.01"),
            volume_step=Decimal("0.01"),
            max_spread_points=90,
            risk_pct_scalp=Decimal("0.50"),
            risk_pct_swing=Decimal("1.00"),
            enabled=True,
        )
        db_session.add(pair)
    db_session.query(TradeLedger).filter_by(symbol="GOLD#").delete()
    db_session.query(LearnedPairRule).filter_by(symbol="GOLD#", status="LIVE").delete()
    db_session.commit()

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
        htf_bias_consensus="BULLISH",
        setup_archetype="BOS_FVG_CONTINUATION",
        armed_at_utc=fixed_now,
        expires_at_utc=datetime(2026, 10, 7, 12, 30, tzinfo=timezone.utc),
    )
    db_session.add(plan)
    db_session.commit()

    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    created_trade_ids = []
    try:
        with patch("backend.app.ai_brain.scheduler.now_utc", return_value=fixed_now), patch.object(
            mt5_connector, "is_connected", False
        ), patch("backend.app.ai_brain.scheduler.manager.broadcast", new=AsyncMock()):
            # 1. HALTED
            st.execution_mode = "HALTED"
            db_session.commit()
            r1 = await sched.validate_and_dispatch_plan(plan, 2650.0, 2640.0, 2665.0, 2675.0, 20, 5.0, "BULLISH", db_session)
            assert (r1["dispatched"], r1["status"]) == (False, "HALTED")

            # 2. MONITOR
            st.execution_mode = "MONITOR"
            db_session.commit()
            r2 = await sched.validate_and_dispatch_plan(plan, 2650.0, 2640.0, 2665.0, 2675.0, 20, 5.0, "BULLISH", db_session)
            assert (r2["dispatched"], r2["status"]) == (False, "MONITOR_ONLY")

            # 3. SPREAD_REJECTED (100 pts > max_spread 90, while 1.00 / 10.00 = 10% <= 15% geometry limit)
            st.execution_mode = "COPILOT"
            db_session.commit()
            r3 = await sched.validate_and_dispatch_plan(plan, 2650.0, 2640.0, 2665.0, 2675.0, 100, 5.0, "BULLISH", db_session)
            assert (r3["dispatched"], r3["status"]) == (False, "SPREAD_REJECTED")

            # 4. BLOCKED_HTF_COUNTER_TREND
            r4 = await sched.validate_and_dispatch_plan(plan, 2650.0, 2640.0, 2665.0, 2675.0, 20, 5.0, "BEARISH", db_session)
            assert (r4["dispatched"], r4["status"]) == (False, "BLOCKED_HTF_COUNTER_TREND")

            # 5. Clean COPILOT pass -> stages PLANNED trade
            r5 = await sched.validate_and_dispatch_plan(plan, 2650.0, 2640.0, 2665.0, 2675.0, 20, 5.0, "BULLISH", db_session)
            assert (r5["dispatched"], r5["status"]) == (True, "PLANNED")
            assert r5["trade_id"] is not None
            created_trade_ids.append(r5["trade_id"])
    finally:
        if created_trade_ids:
            db_session.query(TradeLedger).filter(TradeLedger.id.in_(created_trade_ids)).delete(synchronize_session=False)
        db_session.query(TradePlan).filter_by(id=plan.id).delete()
        prof.last_equity = prev_eq
        st.execution_mode = prev_mode
        st.active_account_type = prev_acc
        st.paper_trading_enabled = prev_paper
        db_session.commit()


# =============================================================================
# 4. GOLDEN RULE FILTERING TESTS
# =============================================================================

def test_golden_rule_evaluation_and_filter(db_session):
    """Freeze exact structured & legacy rule evaluation semantics."""
    # Direct condition evaluation
    assert evaluate_condition_against_context(
        {"field": "adr_used_pct", "op": ">=", "value": 85.0},
        {"adr_used_pct": 88.5},
    ) is True
    assert evaluate_condition_against_context(
        {"field": "adr_used_pct", "op": ">=", "value": 85.0},
        {"adr_used_pct": 40.0},
    ) is False
    assert evaluate_condition_against_context(
        {"field": "session", "op": "in", "value": ["ASIAN_RANGE", "OFF_HOURS"]},
        {"session": "asian_range"},
    ) is True

    sym = "AUDUSD#"
    db_session.query(LearnedPairRule).filter_by(symbol=sym).delete()
    r_struct = LearnedPairRule(
        rule_code="GOLDEN_AUD_ADR",
        symbol=sym,
        mode="SCALP",
        status="LIVE",
        condition_json=json.dumps({"field": "adr_used_pct", "op": ">=", "value": 90.0}),
        action_json=json.dumps({"action": "BLOCK", "reason": "ADR exhausted"}),
    )
    r_legacy_inert = LearnedPairRule(
        rule_code="GOLDEN_AUD_INERT",
        symbol=sym,
        mode="SCALP",
        status="LIVE",
        condition_json=json.dumps({"indicator": "liquidity_sweep", "op": "==", "val": "X", "filter_action": "BLOCK_BUY"}),
        action_json=json.dumps({"action": "BLOCK", "reason": "Legacy sweep"}),
    )
    db_session.add_all([r_struct, r_legacy_inert])
    db_session.commit()

    try:
        # Low ADR: neither rule blocks (legacy inert rule never blanket-blocks)
        blk1, msg1 = forensic_learner.check_live_rules_filter(
            sym, "SCALP", "BUY", db_session, context={"adr_used_pct": 45.0}, increment_triggers=False
        )
        assert (blk1, msg1) == (False, None)

        # High ADR: structured rule blocks deterministically
        blk2, msg2 = forensic_learner.check_live_rules_filter(
            sym, "SCALP", "BUY", db_session, context={"adr_used_pct": 95.0}, increment_triggers=False
        )
        assert blk2 is True
        assert "GOLDEN_AUD_ADR" in (msg2 or "")
    finally:
        db_session.query(LearnedPairRule).filter_by(symbol=sym).delete()
        db_session.commit()


# =============================================================================
# 5. GOLDEN ORDER REQUEST CONSTRUCTION TESTS
# =============================================================================

@pytest.mark.asyncio
async def test_golden_order_request_market_and_tp_clamp(db_session):
    """Freeze exact MT5 order_send payload for MARKET order with max_tp_price_distance clamp."""
    prof = db_session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
    if not prof:
        prof = MT5AccountProfile(account_type="DEMO", server="XMGlobal-MT5 10", login_id=1, last_equity=Decimal("5000.00"))
        db_session.add(prof)
        db_session.commit()

    rep = GeminiAnalysisReport(
        account_type="DEMO",
        symbol="GOLD#",
        market_regime="TRENDING_EXPANSION",
        decision="EXECUTE_SCALP",
        recommended_mode="SCALP",
        confidence=Decimal("0.90"),
        entry_price=Decimal("2650.00"),
        stop_loss=Decimal("2645.00"),
        tp1=Decimal("2660.00"),
        tp2=Decimal("2750.00"),  # +100 > GOLD# max_tp_price_distance=45.0 -> clamped to 2695.00
        thesis_text="Golden MARKET order + TP clamp test",
        execution_status="PLANNED",
    )
    db_session.add(rep)
    db_session.commit()

    captured = []
    fake_mt5 = MagicMock()
    fake_mt5.ORDER_FILLING_IOC = 2
    fake_mt5.ORDER_FILLING_FOK = 1
    fake_mt5.ORDER_FILLING_RETURN = 0
    fake_mt5.ORDER_TYPE_BUY = 0
    fake_mt5.ORDER_TYPE_SELL = 1
    fake_mt5.TRADE_ACTION_DEAL = 1
    fake_mt5.symbol_info.return_value = SimpleNamespace(
        digits=2,
        filling_mode=2,
        trade_contract_size=100.0,
        trade_tick_size=0.01,
        trade_tick_value=1.0,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
    )
    fake_mt5.symbol_info_tick.return_value = SimpleNamespace(ask=2650.10, bid=2649.90, time=1791369000)
    fake_mt5.account_info.return_value = SimpleNamespace(equity=5000.0)

    def _send(req):
        captured.append(dict(req))
        return SimpleNamespace(retcode=10009, order=880022, price=req["price"], volume=req["volume"], comment="DONE")

    fake_mt5.order_send.side_effect = _send

    async def _run_pos(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    try:
        with patch.dict("sys.modules", {"MetaTrader5": fake_mt5}), patch.object(
            mt5_connector, "is_connected", True
        ), patch("backend.app.ai_brain.scheduler.mt5_actor.run_position", side_effect=_run_pos), patch(
            "backend.app.ai_brain.scheduler.manager.broadcast", new=AsyncMock()
        ):
            await sched._dispatch_auto_order(
                report=rep,
                symbol="GOLD#",
                mode="SCALP",
                magic=1001,
                direction="BUY",
                lots=0.05,
                entry=2650.00,
                sl=2645.00,
                tp1=2660.00,
                tp2=2750.00,
                account_type="DEMO",
                db=db_session,
                is_limit_order=False,
                atr14_override=5.0,
            )

        assert len(captured) == 1
        req = captured[0]
        assert req["action"] == fake_mt5.TRADE_ACTION_DEAL
        assert req["symbol"] == "GOLD#"
        assert req["type"] == fake_mt5.ORDER_TYPE_BUY
        assert req["price"] == 2650.10
        assert req["sl"] == 2645.00
        # Clamped to 2650.10 + 45.0 = 2695.10; SL dist 5.10 -> $25 / $510 = 0.049 -> 0.04 lots
        assert req["tp"] == 2695.10
        assert req["volume"] == 0.04
        assert req["magic"] == 1001
        assert req["deviation"] == 20
        assert req["type_filling"] == fake_mt5.ORDER_FILLING_IOC
        assert req["comment"] == "AUTO_SCALP"
    finally:
        db_session.query(TradeLedger).filter_by(order_ticket=880022).delete()
        db_session.query(GeminiAnalysisReport).filter_by(id=rep.id).delete()
        db_session.commit()
