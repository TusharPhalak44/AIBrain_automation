"""AIBrain V4 Phase 2 Tests: Strategy Arbiter, Concurrency/Idempotency, Portfolio Overlap & Attribution."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from unittest.mock import AsyncMock, patch

import numpy as np
import pandas as pd
import pytest

from backend.app.ai_brain.portfolio_risk import (
    check_portfolio_overlap,
    compute_net_currency_exposure,
    compute_rolling_return_correlation_clusters,
)
from backend.app.ai_brain.scheduler import scheduler
from backend.app.ai_brain.strategy_arbiter import (
    SignalCandidate,
    StrategyArbiter,
    strategy_arbiter,
)
from backend.app.core.auth import ensure_api_auth_token
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import (
    AppSettings,
    MT5AccountProfile,
    StrategyConflict,
    StrategyScript,
    TradeLedger,
    TradePlan,
)
from backend.app.mt5_bridge.order_executor import ExecutionResult


def test_phase2_conflicting_strategies_wait_and_margin_htf_win(db_session):
    """Opposite directions => WAIT + StrategyConflict row unless score margin & HTF align."""
    arb = StrategyArbiter()
    db_session.query(StrategyConflict).delete(synchronize_session=False)
    db_session.commit()

    buy_c = SignalCandidate(
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        source="SANDBOX_STRATEGY",
        strategy_id=1,
        strategy_name="Sweep FVG",
        bar_time="2026-12-08T10:00:00+00:00",
        entry=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2675.0,
        score=0.72,
        confidence=0.72,
    )
    sell_c = SignalCandidate(
        symbol="GOLD#",
        mode="SCALP",
        direction="SELL",
        source="GEMINI_PLAN",
        strategy_id=2,
        strategy_name="Reversal Plan",
        bar_time="2026-12-08T10:00:00+00:00",
        entry=2650.0,
        sl=2660.0,
        tp1=2635.0,
        tp2=2625.0,
        score=0.65,
        confidence=0.65,
    )

    # Margin = 0.07 < 0.20 => WAIT and persist StrategyConflict
    dec_wait = arb.arbitrate(
        candidates=[buy_c, sell_c],
        htf_consensus="BULLISH",
        conflict_score_margin=0.20,
        db=db_session,
    )
    assert dec_wait.decision == "WAIT"
    assert dec_wait.conflict_detected is True
    assert dec_wait.conflict_id is not None
    row = db_session.query(StrategyConflict).filter_by(id=dec_wait.conflict_id).first()
    assert row is not None
    assert row.decision == "WAIT"
    assert row.symbol == "GOLD#"

    # Now BUY beats SELL by 0.25 >= 0.20 AND agrees with BULLISH HTF => PROCEED BUY
    buy_strong = SignalCandidate(
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        source="SANDBOX_STRATEGY",
        strategy_id=1,
        strategy_name="Sweep FVG",
        bar_time="2026-12-08T10:15:00+00:00",
        entry=2650.0,
        sl=2640.0,
        tp1=2665.0,
        tp2=2675.0,
        score=0.90,
        confidence=0.90,
    )
    dec_win = arb.arbitrate(
        candidates=[buy_strong, sell_c],
        htf_consensus="BULLISH",
        conflict_score_margin=0.20,
        db=db_session,
    )
    assert dec_win.decision == "PROCEED"
    assert dec_win.selected is not None
    assert dec_win.selected.direction == "BUY"
    assert dec_win.conflict_detected is True

    # Same 0.25 margin, but HTF is NEUTRAL => MUST WAIT
    dec_neutral = arb.arbitrate(
        candidates=[buy_strong, sell_c],
        htf_consensus="NEUTRAL",
        conflict_score_margin=0.20,
        db=db_session,
    )
    assert dec_neutral.decision == "WAIT"


def test_phase2_duplicate_signals_consecutive_bars_and_target_precedence():
    """Consecutive-bar duplicates merge into 1 candidate; M15 structure targets override hints."""
    arb = StrategyArbiter()
    c1 = SignalCandidate(
        symbol="EURUSD#",
        mode="SCALP",
        direction="BUY",
        source="SANDBOX_STRATEGY",
        strategy_id=11,
        strategy_name="Strat A",
        timeframe="M15",
        bar_time="2026-12-08T09:00:00+00:00",
        entry=1.0800,
        sl=1.0770,
        tp1=1.0830,
        tp2=1.0845,
        score=0.70,
    )
    c2 = SignalCandidate(
        symbol="EURUSD#",
        mode="SCALP",
        direction="BUY",
        source="BUILTIN_STRATEGY",
        strategy_id=12,
        strategy_name="Strat B",
        timeframe="M15",
        bar_time="2026-12-08T09:15:00+00:00",  # 1 bar later <= dedupe_window_bars=2
        entry=1.0800,
        sl=1.0780,
        tp1=1.0840,
        tp2=1.0860,
        score=0.75,
    )
    m15_targets = {
        "has_valid_target": True,
        "entry": 1.0800,
        "sl_candidate": 1.0785,
        "candidate_tp1": 1.0825,
        "candidate_tp2": 1.0850,
    }

    dec = arb.arbitrate(
        candidates=[c1, c2],
        htf_consensus="BULLISH",
        short_horizon_targets=m15_targets,
        dedupe_window_bars=2,
    )
    assert dec.decision == "PROCEED"
    assert dec.deduped_count == 1
    assert len(dec.supporting_strategies) == 2
    assert set(dec.strategy_ids) == {11, 12}
    # Authoritative M15 structure targets MUST override strategy SL/TP hints
    assert dec.selected.target_source == "M15_STRUCTURE"
    assert dec.selected.sl == pytest.approx(1.0785)
    assert dec.selected.tp1 == pytest.approx(1.0825)
    assert dec.selected.tp2 == pytest.approx(1.0850)
    assert dec.selected.strategy_hint_sl is not None
    assert len(dec.target_precedence_log) == 2


def test_phase2_scalp_swing_policy_and_expectancy_priority():
    """SWING_OWNS_DIRECTION blocks opposing SCALP; SWING_ONLY blocks all SCALP; expectancy ranks remaining."""
    arb = StrategyArbiter()
    scalp_sell = SignalCandidate(
        symbol="BTCUSD#",
        mode="SCALP",
        direction="SELL",
        strategy_id=21,
        strategy_name="Scalp Short",
        entry=90000.0,
        sl=90600.0,
        tp1=89100.0,
        tp2=88500.0,
        score=0.80,
    )
    scalp_buy = SignalCandidate(
        symbol="BTCUSD#",
        mode="SCALP",
        direction="BUY",
        strategy_id=22,
        strategy_name="Scalp Long",
        entry=90000.0,
        sl=89400.0,
        tp1=90900.0,
        tp2=91500.0,
        score=0.70,
    )
    # Active SWING is BUY -> opposing SCALP SELL is dropped under SWING_OWNS_DIRECTION
    dec = arb.arbitrate(
        candidates=[scalp_sell],
        htf_consensus="BULLISH",
        active_swing_direction="BUY",
        scalp_swing_policy="SWING_OWNS_DIRECTION",
    )
    assert dec.decision == "WAIT"
    assert "SWING_OWNS_DIRECTION" in dec.reason

    # Same-direction SCALP BUY is allowed under SWING_OWNS_DIRECTION, blocked under SWING_ONLY
    dec_same = arb.arbitrate(
        candidates=[scalp_buy],
        htf_consensus="BULLISH",
        active_swing_direction="BUY",
        scalp_swing_policy="SWING_OWNS_DIRECTION",
    )
    assert dec_same.decision == "PROCEED"
    assert dec_same.selected.direction == "BUY"

    dec_swing_only = arb.arbitrate(
        candidates=[scalp_buy],
        htf_consensus="BULLISH",
        active_swing_direction="BUY",
        scalp_swing_policy="SWING_ONLY",
    )
    assert dec_swing_only.decision == "WAIT"

    # Expectancy priority: SWING strategy with higher rolling expectancy beats SCALP with higher raw score
    swing_buy = SignalCandidate(
        symbol="BTCUSD#",
        mode="SWING",
        direction="BUY",
        strategy_id=30,
        strategy_name="Proven Swing",
        entry=90000.0,
        sl=89000.0,
        tp1=91500.0,
        tp2=93000.0,
        score=0.60,
    )
    dec_rank = arb.arbitrate(
        candidates=[scalp_buy, swing_buy],
        htf_consensus="BULLISH",
        scalp_swing_policy="ALLOW_INDEPENDENT",
        strategy_expectancies={22: -0.05, 30: 0.35},
    )
    assert dec_rank.decision == "PROCEED"
    assert dec_rank.selected.strategy_id == 30


def test_phase2_supersede_armed_plans_single_active_per_symbol_mode(db_session):
    """Arming a newer TradePlan marks prior ARMED plan SUPERSEDED (never EXPIRED or two fighting)."""
    db_session.query(TradePlan).filter_by(symbol="GOLD#").delete(synchronize_session=False)
    db_session.commit()

    now = now_utc()
    p1 = TradePlan(
        account_type="DEMO",
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2648.0"),
        zone_high=Decimal("2651.0"),
        invalidation_price=Decimal("2644.0"),
        armed_at_utc=now,
        expires_at_utc=now + timedelta(minutes=60),
    )
    db_session.add(p1)
    db_session.commit()

    superseded = strategy_arbiter.supersede_armed_plans(db_session, "GOLD#", "SCALP", reason="New M15 plan armed")
    p2 = TradePlan(
        account_type="DEMO",
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2652.0"),
        zone_high=Decimal("2655.0"),
        invalidation_price=Decimal("2648.0"),
        armed_at_utc=now,
        expires_at_utc=now + timedelta(minutes=60),
    )
    db_session.add(p2)
    db_session.commit()
    db_session.refresh(p1)

    assert superseded == 1
    assert p1.status == "SUPERSEDED"
    armed_count = db_session.query(TradePlan).filter_by(symbol="GOLD#", mode="SCALP", status="ARMED").count()
    assert armed_count == 1


@pytest.mark.asyncio
async def test_phase2_simultaneous_dispatch_creates_exactly_one_order(db_session):
    """TOCTOU test: two concurrent validate_and_dispatch_plan calls produce EXACTLY 1 broker order & 1 ledger row."""
    db_session.query(TradeLedger).filter(TradeLedger.symbol.like("%GOLD%")).delete(synchronize_session=False)
    db_session.query(TradePlan).filter(TradePlan.symbol.like("%GOLD%")).delete(synchronize_session=False)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    st.execution_mode = "AUTO"
    st.active_account_type = "DEMO"
    st.paper_trading_enabled = False
    prof = db_session.query(MT5AccountProfile).filter_by(account_type="DEMO").first()
    prof.last_equity = Decimal("10000.00")
    prof.last_balance = Decimal("10000.00")
    prof.updated_at_utc = now_utc()
    db_session.commit()

    now = now_utc()
    plan = TradePlan(
        account_type="DEMO",
        symbol="GOLD#",
        mode="SCALP",
        direction="BUY",
        status="ARMED",
        zone_low=Decimal("2648.0"),
        zone_high=Decimal("2652.0"),
        invalidation_price=Decimal("2640.0"),
        htf_bias_consensus="BULLISH",
        armed_at_utc=now,
        expires_at_utc=now + timedelta(minutes=60),
    )
    db_session.add(plan)
    db_session.commit()
    db_session.refresh(plan)

    send_calls = 0

    async def fake_execute_auto_order(**kwargs):
        nonlocal send_calls
        # Yield to event loop so a race without per-symbol locking would interleave here!
        await asyncio.sleep(0.05)
        send_calls += 1
        return ExecutionResult(
            ok=True,
            status="EXECUTED",
            ticket=880000 + send_calls,
            symbol="GOLD#",
            fill_price=2650.0,
            final_sl=2640.0,
            final_tp=2675.0,
            lots=0.05,
            is_limit_order=False,
            is_paper=False,
            account_type="DEMO",
            equity_used=10000.0,
            risk_pct_used=0.5,
            message="Mocked fill",
        )

    monday_london = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    with patch("backend.app.ai_brain.scheduler.now_utc", return_value=monday_london), \
         patch("backend.app.ai_brain.gate_chain.now_utc", return_value=monday_london), \
         patch("backend.app.ai_brain.scheduler.order_executor.execute_auto_order", side_effect=fake_execute_auto_order), \
         patch("backend.app.ai_brain.scheduler.mt5_connector") as mock_mt5, \
         patch("backend.app.ai_brain.scheduler.manager.broadcast", new=AsyncMock()):
        mock_mt5.is_connected = False
        r1, r2 = await asyncio.gather(
            scheduler.validate_and_dispatch_plan(
                plan=plan,
                entry_price=2650.0,
                sl=2640.0,
                tp1=2665.0,
                tp2=2675.0,
                spread_points=10,
                m15_atr_14=6.0,
                htf_bias_consensus="BULLISH",
                db=db_session,
            ),
            scheduler.validate_and_dispatch_plan(
                plan=plan,
                entry_price=2650.0,
                sl=2640.0,
                tp1=2665.0,
                tp2=2675.0,
                spread_points=10,
                m15_atr_14=6.0,
                htf_bias_consensus="BULLISH",
                db=db_session,
            ),
        )

    assert send_calls == 1, f"Expected exactly 1 broker order under concurrent dispatch, got {send_calls}"
    dispatched_flags = [r1["dispatched"], r2["dispatched"]]
    assert dispatched_flags.count(True) == 1
    assert dispatched_flags.count(False) == 1
    rejected = r2 if r1["dispatched"] else r1
    assert rejected["status"] in ("DUPLICATE_IDEMPOTENCY_KEY", "SKIP_POSITION_ALREADY_OPEN")

    rows = db_session.query(TradeLedger).filter_by(idempotency_key=f"plan:{plan.id}").all()
    assert len(rows) == 1


def test_phase2_correlated_usd_stacking_and_open_risk_caps():
    """Long EURUSD + short USDJPY + short USDCHF = -3 net USD => blocked; open risk USD/R caps enforced."""
    open_trades = [
        {"symbol": "EURUSD#", "direction": "BUY", "entry_price": 1.0800, "sl": 1.0750, "lots": 0.10},
        {"symbol": "USDJPY#", "direction": "SELL", "entry_price": 150.00, "sl": 150.50, "lots": 0.10},
    ]
    exp = compute_net_currency_exposure(open_trades, proposed_symbol="USDCHF#", proposed_direction="SELL")
    assert exp["current"]["USD"] == -2
    assert exp["after_proposed"]["USD"] == -3

    ok, msg, _ = check_portfolio_overlap(
        symbol="USDCHF#",
        direction="SELL",
        open_trades=open_trades,
        max_net_currency_exposure=2,
    )
    assert ok is False
    assert "NET_CURRENCY_EXPOSURE_CAP" in msg
    assert "USD" in msg

    # Open risk in R cap check (2 open + 1 proposed = 3R > cap 2.5R)
    ok_r, msg_r, _ = check_portfolio_overlap(
        symbol="GOLD#",
        direction="BUY",
        open_trades=open_trades,
        max_total_open_risk_r=2.5,
        proposed_risk_r=1.0,
    )
    assert ok_r is False
    assert "PORTFOLIO_OPEN_RISK_R_CAP" in msg_r

    # Rolling-return correlation cluster detection on tightly co-moving assets
    idx = np.arange(60)
    base_series = 100.0 + np.cumsum(np.sin(idx / 3.0) + 0.2)
    df_a = pd.DataFrame({"close": base_series})
    df_b = pd.DataFrame({"close": base_series * 2.0 + 5.0})
    clust = compute_rolling_return_correlation_clusters({"GOLD#": df_a, "SILVER#": df_b}, threshold=0.80)
    assert ["GOLD", "SILVER"] in clust["clusters"]


def test_phase2_deterministic_fallback_when_gemini_off():
    """Deterministic fallback generates valid candidate with zero Gemini calls when HTF+M15 valid."""
    sh_targets = {
        "has_valid_target": True,
        "sl_candidate": 2640.0,
        "candidate_tp1": 2665.0,
        "candidate_tp2": 2675.0,
        "adr_used_pct": 35.0,
        "dealing_range_pct": 42.0,
    }
    cand = strategy_arbiter.build_deterministic_fallback_candidate(
        symbol="GOLD#",
        mode="SCALP",
        htf_consensus="BULLISH",
        entry=2650.0,
        short_horizon_targets=sh_targets,
        bar_time="2026-12-08T10:00:00+00:00",
    )
    assert cand is not None
    assert cand.source == "DETERMINISTIC_FALLBACK"
    assert cand.direction == "BUY"
    assert cand.planned_rr() == pytest.approx(2.5)

    # Neutral HTF => None
    cand_neutral = strategy_arbiter.build_deterministic_fallback_candidate(
        symbol="GOLD#",
        mode="SCALP",
        htf_consensus="NEUTRAL",
        entry=2650.0,
        short_horizon_targets=sh_targets,
    )
    assert cand_neutral is None


def test_phase2_attribution_and_per_strategy_trades_api(db_session):
    """Per-strategy trade endpoint and /api/trades?strategy_id return attributed trades + audit fields."""
    from fastapi.testclient import TestClient
    from backend.app.api.server import app

    client = TestClient(app)
    strat = db_session.query(StrategyScript).first()
    assert strat is not None

    db_session.query(TradeLedger).filter_by(idempotency_key=f"test_attr_{strat.id}_998877").delete(synchronize_session=False)
    db_session.commit()

    t = TradeLedger(
        account_type="DEMO",
        position_id=998877,
        order_ticket=998877,
        symbol="GOLD#",
        magic_number=1001,
        mode="SCALP",
        direction="BUY",
        status="CLOSED",
        entry_order_type="MARKET",
        strategy_id=strat.id,
        idempotency_key=f"test_attr_{strat.id}_998877",
        strategy_ids_json=json.dumps([strat.id, 999]),
        signal_source="SANDBOX_STRATEGY",
        arbiter_decision_json=json.dumps({"decision": "PROCEED", "supporting_strategies": [{"strategy_id": strat.id}]}),
        gate_result_json=json.dumps({"allowed": True, "gate_name": None}),
        lots=Decimal("0.05"),
        initial_lots=Decimal("0.05"),
        entry_price=Decimal("2650.0"),
        sl=Decimal("2640.0"),
        initial_sl=Decimal("2640.0"),
        tp1=Decimal("2665.0"),
        tp2=Decimal("2675.0"),
        net_pnl=Decimal("42.50"),
        opened_at_utc=now_utc(),
        closed_at_utc=now_utc(),
    )
    db_session.add(t)
    db_session.commit()

    headers = {"Authorization": f"Bearer {ensure_api_auth_token()}"}
    resp = client.get(f"/api/strategies/{strat.id}/trades", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["strategy_id"] == strat.id
    assert body["count"] >= 1
    found = [row for row in body["trades"] if row["idempotency_key"] == f"test_attr_{strat.id}_998877"]
    assert len(found) == 1
    assert found[0]["signal_source"] == "SANDBOX_STRATEGY"
    assert found[0]["arbiter_decision"]["decision"] == "PROCEED"
    assert found[0]["gate_result"]["allowed"] is True

    # Query via /api/trades?strategy_id=999 (secondary supporting strategy in strategy_ids_json)
    resp2 = client.get("/api/trades?strategy_id=999&scope=all_time", headers=headers)
    assert resp2.status_code == 200
    assert any(r["idempotency_key"] == f"test_attr_{strat.id}_998877" for r in resp2.json())
