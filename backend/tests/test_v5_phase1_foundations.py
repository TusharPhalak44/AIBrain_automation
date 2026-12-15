"""Phase 1 (Foundations) Acceptance Tests for AIBrain V5.

Covers every requirement in Build Plan Sections 1, 7, 10, 11:
  1. Write-ahead SUBMITTING ledger intent + simulated post-send DB failure + restart reconciliation.
  2. Mode safety (re-reading execution_mode immediately before order_send; HALTED always blocks).
  3. Strict single-thread mt5_actor enforcement across account_state, watchdog, scheduler, reconciler, executor.
  4. Single-authority RiskGovernor enforcing every Section 7 limit (daily 2%, weekly 4%, peak-to-trough 8%,
     consecutive losses 4 -> 4h pause, margin 15%, total open risk 2%, net FX +/-2, rolling corr > 0.80,
     per-combination 2x MC DD -> PROBATION, LIVE_SMALL 0.1%, reduce-only [0.0, 1.0] multiplier).
  5. Single unified reconciler (and removal of dead scheduler loops).
  6. Python -> EA 5s heartbeat file + EA backstop (+1% daily DD).
  7. Production code never imports backend.tests or synthetic data generators.
  8. .env.example / .gitignore security hygiene.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from backend.app.ai_brain.scheduler import LiveIntervalScheduler
from backend.app.core.account_state import AccountSnapshot, account_state_service
from backend.app.core.clock_sync import now_utc
from backend.app.core.risk_governor import (
    clamp_adaptive_risk_multiplier,
    risk_governor,
)
from backend.app.core.watchdog import WatchdogService
from backend.app.db.models import AppSettings, RiskGovernorState, SystemHealthEvent, TradeLedger
from backend.app.mt5_bridge.connector import mt5_connector
from backend.app.mt5_bridge.deal_reconciler import DealReconciler
from backend.app.mt5_bridge.mt5_actor import mt5_actor
from backend.app.mt5_bridge.order_executor import (
    extract_order_comment_hash,
    make_order_comment_hash,
    order_executor,
)


def _fake_mt5():
    fake = MagicMock()
    fake.ORDER_TYPE_BUY = 0
    fake.ORDER_TYPE_SELL = 1
    fake.ORDER_TYPE_BUY_LIMIT = 2
    fake.ORDER_TYPE_SELL_LIMIT = 3
    fake.ORDER_FILLING_FOK = 0
    fake.ORDER_FILLING_IOC = 1
    fake.ORDER_FILLING_RETURN = 2
    fake.ORDER_TIME_GTC = 0
    fake.ORDER_TIME_SPECIFIED = 2
    fake.TRADE_ACTION_DEAL = 1
    fake.TRADE_ACTION_PENDING = 5
    fake.TRADE_ACTION_SLTP = 6
    fake.TRADE_ACTION_REMOVE = 8
    fake.TRADE_RETCODE_DONE = 10009
    fake.DEAL_ENTRY_IN = 0
    fake.DEAL_ENTRY_OUT = 1
    fake.DEAL_ENTRY_INOUT = 2
    fake.terminal_info.return_value = SimpleNamespace(connected=True)
    fake.symbol_info.return_value = SimpleNamespace(
        digits=2,
        point=0.01,
        filling_mode=2,
        trade_contract_size=100.0,
        trade_tick_size=0.01,
        trade_tick_value=1.0,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
        stops_level=0,
        visible=True,
    )
    fake.symbol_info_tick.return_value = SimpleNamespace(
        ask=2650.10, bid=2650.00, time=int(now_utc().timestamp())
    )
    fake.account_info.return_value = SimpleNamespace(
        equity=10000.0, balance=10000.0, margin=100.0, margin_free=9900.0, profit=0.0
    )
    return fake


# ---------------------------------------------------------------------------
# 1. Write-ahead SUBMITTING row + DB failure after order_send + restart recovery
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_write_ahead_order_crash_recovery(db_session):
    """Rule 4 & Section 10: Simulate DB failure after order_send; restart reconciler recovers and links SUBMITTING row."""
    idem_key = "WA_TEST_CRASH_RECOVERY_001"
    expected_hash = make_order_comment_hash(idem_key)
    db_session.query(TradeLedger).filter(
        (TradeLedger.idempotency_key == idem_key) | (TradeLedger.position_id == 554433)
    ).delete(synchronize_session=False)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig_mode = st.execution_mode
    orig_acc = st.active_account_type
    st.execution_mode = "AUTO"
    st.active_account_type = "DEMO"
    db_session.commit()

    fake = _fake_mt5()
    sent_requests = []
    pre_send_status_seen = []

    def _order_send(req):
        sent_requests.append(dict(req))
        # Assert the SUBMITTING row ALREADY exists in MySQL before order_send executes!
        row_before = db_session.query(TradeLedger).filter_by(idempotency_key=idem_key).populate_existing().first()
        pre_send_status_seen.append(row_before.status if row_before else None)
        return SimpleNamespace(retcode=10009, order=554433, deal=889911, price=2650.10, volume=0.05, comment=req["comment"])

    fake.order_send.side_effect = _order_send

    # Simulate a DB failure right after order_send succeeded by raising inside db.commit on the post-send update
    orig_commit = db_session.commit
    fail_next_commit = {"armed": False}

    def _post_send_arm_failure():
        fail_next_commit["armed"] = True

    def _flaky_commit():
        if fail_next_commit["armed"]:
            fail_next_commit["armed"] = False
            raise RuntimeError("Simulated MySQL disconnect right after order_send!")
        return orig_commit()

    try:
        with patch.dict("sys.modules", {"MetaTrader5": fake}), \
             patch.object(mt5_connector, "is_connected", True), \
             patch.object(db_session, "commit", side_effect=_flaky_commit):
            res = await order_executor.execute_auto_order(
                symbol="GOLD#",
                mode="SCALP",
                magic=1001,
                direction="BUY",
                lots=0.05,
                entry=2650.10,
                sl=2640.10,
                tp1=2665.10,
                tp2=2675.10,
                account_type="DEMO",
                db=db_session,
                atr14=4.0,
                idempotency_key=idem_key,
                post_send_hook=_post_send_arm_failure,
            )

        assert res.ok is True
        assert pre_send_status_seen == ["SUBMITTING"]
        assert len(sent_requests) == 1
        assert extract_order_comment_hash(sent_requests[0]["comment"]) == expected_hash

        # Because post-send commit failed, the row in DB is still SUBMITTING with position_id=0
        db_session.expire_all()
        stuck = db_session.query(TradeLedger).filter_by(idempotency_key=idem_key).first()
        assert stuck is not None
        assert stuck.status == "SUBMITTING"
        assert stuck.position_id == 0
        assert stuck.order_comment_hash == expected_hash

        # Now simulate restart reconciliation against broker showing live position #554433 with the hash in its comment
        fake.positions_get.return_value = [
            SimpleNamespace(
                ticket=554433,
                symbol="GOLD#",
                volume=0.05,
                price_open=2650.10,
                sl=2640.10,
                tp=2675.10,
                comment=sent_requests[0]["comment"],
            )
        ]
        fake.orders_get.return_value = []
        fake.history_deals_get.return_value = []

        reconciler = DealReconciler()
        with patch.dict("sys.modules", {"MetaTrader5": fake}):
            rec = reconciler.reconcile_open_and_submitting_sync(db=db_session)

        assert rec["status"] == "SUCCESS"
        assert len(rec["recovered_submitting"]) == 1
        db_session.expire_all()
        recovered = db_session.query(TradeLedger).filter_by(idempotency_key=idem_key).first()
        assert recovered.status == "OPEN"
        assert recovered.position_id == 554433
        assert float(recovered.entry_price) == pytest.approx(2650.10)
    finally:
        db_session.query(TradeLedger).filter(
            (TradeLedger.idempotency_key == idem_key) | (TradeLedger.position_id == 554433)
        ).delete(synchronize_session=False)
        st.execution_mode = orig_mode
        st.active_account_type = orig_acc
        db_session.commit()


def test_restart_unmatched_submitting_marked_failed_and_never_resent(db_session):
    """Rule 4: Restart with an unmatched SUBMITTING row marks it FAILED/SUBMIT_ORPHANED and never calls order_send."""
    stale_key = "WA_ORPHAN_STALE_001"
    fresh_key = "WA_ORPHAN_FRESH_002"
    stale_hash = make_order_comment_hash(stale_key)
    fresh_hash = make_order_comment_hash(fresh_key)

    db_session.query(TradeLedger).filter(
        TradeLedger.idempotency_key.in_([stale_key, fresh_key])
    ).delete(synchronize_session=False)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig_acc = st.active_account_type
    st.active_account_type = "DEMO"
    db_session.commit()

    now = now_utc()
    db_session.add_all([
        TradeLedger(
            account_type="DEMO",
            position_id=0,
            order_ticket=0,
            symbol="EURUSD#",
            magic_number=1001,
            mode="SCALP",
            direction="BUY",
            status="SUBMITTING",
            entry_order_type="MARKET",
            idempotency_key=stale_key,
            order_comment_hash=stale_hash,
            lots=Decimal("0.01"),
            initial_lots=Decimal("0.01"),
            entry_price=Decimal("1.1000"),
            sl=Decimal("1.0980"),
            initial_sl=Decimal("1.0980"),
            tp1=Decimal("1.1030"),
            tp2=Decimal("1.1050"),
            opened_at_utc=now - timedelta(seconds=120),  # past 60s grace window
        ),
        TradeLedger(
            account_type="DEMO",
            position_id=0,
            order_ticket=0,
            symbol="GOLD#",
            magic_number=1001,
            mode="SCALP",
            direction="BUY",
            status="SUBMITTING",
            entry_order_type="MARKET",
            idempotency_key=fresh_key,
            order_comment_hash=fresh_hash,
            lots=Decimal("0.01"),
            initial_lots=Decimal("0.01"),
            entry_price=Decimal("2650.00"),
            sl=Decimal("2640.00"),
            initial_sl=Decimal("2640.00"),
            tp1=Decimal("2665.00"),
            tp2=Decimal("2675.00"),
            opened_at_utc=now - timedelta(seconds=10),  # still within 60s grace window
        ),
    ])
    db_session.commit()

    fake = _fake_mt5()
    fake.positions_get.return_value = []
    fake.orders_get.return_value = []
    fake.history_deals_get.return_value = []

    try:
        reconciler = DealReconciler()
        with patch.dict("sys.modules", {"MetaTrader5": fake}):
            rec = reconciler.reconcile_open_and_submitting_sync(db=db_session, orphan_grace_sec=60)

        assert rec["status"] == "SUCCESS"
        assert fake.order_send.call_count == 0

        db_session.expire_all()
        stale_row = db_session.query(TradeLedger).filter_by(idempotency_key=stale_key).first()
        fresh_row = db_session.query(TradeLedger).filter_by(idempotency_key=fresh_key).first()
        assert stale_row.status == "FAILED"
        assert stale_row.exit_reason == "SUBMIT_ORPHANED"
        assert fresh_row.status == "SUBMITTING"
        # Idempotency key remains persisted so the orphaned intent can never be silently re-sent
        sched = LiveIntervalScheduler(session_factory=lambda: db_session)
        assert sched._has_idempotency_key(db_session, stale_key) is True
    finally:
        db_session.query(TradeLedger).filter(
            TradeLedger.idempotency_key.in_([stale_key, fresh_key])
        ).delete(synchronize_session=False)
        st.active_account_type = orig_acc
        db_session.commit()


def test_late_fill_adopts_failed_submit_orphaned_row_and_alerts_telegram(db_session):
    """Late broker fill after 60s grace window adopts FAILED/SUBMIT_ORPHANED row back to OPEN and alerts Telegram."""
    idem_key = "WA_LATE_FILL_ADOPT_001"
    tag = make_order_comment_hash(idem_key)
    ticket = 667788

    db_session.query(TradeLedger).filter(
        (TradeLedger.idempotency_key == idem_key) | (TradeLedger.position_id == ticket)
    ).delete(synchronize_session=False)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig_acc = st.active_account_type
    st.active_account_type = "DEMO"
    db_session.commit()

    db_session.add(
        TradeLedger(
            account_type="DEMO",
            position_id=0,
            order_ticket=0,
            symbol="GOLD#",
            magic_number=1001,
            mode="SCALP",
            direction="BUY",
            status="FAILED",
            exit_reason="SUBMIT_ORPHANED",
            entry_order_type="MARKET",
            idempotency_key=idem_key,
            order_comment_hash=tag,
            lots=Decimal("0.02"),
            initial_lots=Decimal("0.02"),
            entry_price=Decimal("2650.00"),
            sl=Decimal("2640.00"),
            initial_sl=Decimal("2640.00"),
            tp1=Decimal("2665.00"),
            tp2=Decimal("2675.00"),
            opened_at_utc=now_utc() - timedelta(minutes=5),
        )
    )
    db_session.commit()

    fake = _fake_mt5()
    fake.positions_get.return_value = [
        SimpleNamespace(
            ticket=ticket,
            symbol="GOLD#",
            volume=0.02,
            price_open=2650.40,
            sl=2640.00,
            tp=2675.00,
            comment=f"AU_SCA|{tag}",
        )
    ]
    fake.orders_get.return_value = []
    fake.history_deals_get.return_value = []

    tg_mock = AsyncMock(return_value=True)
    try:
        reconciler = DealReconciler()
        with patch.dict("sys.modules", {"MetaTrader5": fake}), patch(
            "backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_system_guardrail",
            new=tg_mock,
        ):
            rec = reconciler.reconcile_open_and_submitting_sync(db=db_session)

        assert rec["status"] == "SUCCESS"
        assert len(rec["adopted_late_fills"]) == 1
        assert rec["adopted_late_fills"][0]["position_id"] == ticket
        assert rec["unknown_ab_positions"] == []

        db_session.expire_all()
        row = db_session.query(TradeLedger).filter_by(idempotency_key=idem_key).first()
        assert row.status == "OPEN"
        assert row.position_id == ticket
        assert row.order_ticket == ticket
        assert row.exit_reason is None
        assert float(row.entry_price) == pytest.approx(2650.40)

        tg_mock.assert_awaited_once()
        call_kwargs = tg_mock.call_args.kwargs
        assert call_kwargs["alert_type"] == "LATE_FILL_ADOPTED"
        assert str(ticket) in call_kwargs["details"]

        ev = (
            db_session.query(SystemHealthEvent)
            .filter_by(component="RECONCILER", title="Late Broker Fill Adopted")
            .order_by(SystemHealthEvent.id.desc())
            .first()
        )
        assert ev is not None
    finally:
        db_session.query(TradeLedger).filter(
            (TradeLedger.idempotency_key == idem_key) | (TradeLedger.position_id == ticket)
        ).delete(synchronize_session=False)
        st.active_account_type = orig_acc
        db_session.commit()


def test_unknown_ab_hash_position_raises_critical_alert_and_never_ignored(db_session):
    """A live broker position carrying an unknown AB_ hash raises a CRITICAL health event & Telegram alert."""
    unknown_tag = make_order_comment_hash("NEVER_RECORDED_INTENT_999")
    ticket = 778899

    db_session.query(TradeLedger).filter(
        (TradeLedger.position_id == ticket) | (TradeLedger.order_comment_hash == unknown_tag)
    ).delete(synchronize_session=False)
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig_acc = st.active_account_type
    st.active_account_type = "DEMO"
    db_session.commit()

    fake = _fake_mt5()
    fake.positions_get.return_value = [
        SimpleNamespace(
            ticket=ticket,
            symbol="EURUSD#",
            volume=0.05,
            price_open=1.1025,
            sl=1.0990,
            tp=1.1095,
            comment=f"AU_SCA|{unknown_tag}",
        )
    ]
    fake.orders_get.return_value = []
    fake.history_deals_get.return_value = []

    tg_mock = AsyncMock(return_value=True)
    try:
        reconciler = DealReconciler()
        with patch.dict("sys.modules", {"MetaTrader5": fake}), patch(
            "backend.app.ai_brain.telegram_notifier.telegram_notifier.notify_system_guardrail",
            new=tg_mock,
        ):
            rec1 = reconciler.reconcile_open_and_submitting_sync(db=db_session)
            rec2 = reconciler.reconcile_open_and_submitting_sync(db=db_session)

        assert rec1["status"] == "SUCCESS"
        assert len(rec1["unknown_ab_positions"]) == 1
        assert rec1["unknown_ab_positions"][0]["position_id"] == ticket
        assert rec1["unknown_ab_positions"][0]["hash"] == unknown_tag
        # Still reported on subsequent cycle, without spamming duplicate Telegram alerts
        assert len(rec2["unknown_ab_positions"]) == 1
        tg_mock.assert_awaited_once()
        call_kwargs = tg_mock.call_args.kwargs
        assert call_kwargs["alert_type"] == "UNKNOWN_AB_POSITION"
        assert call_kwargs["severity"] == "CRITICAL"
        assert unknown_tag in call_kwargs["details"]

        ev = (
            db_session.query(SystemHealthEvent)
            .filter_by(component="RECONCILER", severity="CRITICAL", title="Unknown AB_ Position Detected on Broker")
            .order_by(SystemHealthEvent.id.desc())
            .first()
        )
        assert ev is not None
    finally:
        st.active_account_type = orig_acc
        db_session.commit()


# ---------------------------------------------------------------------------
# 2. Mode safety: re-read execution_mode immediately before order_send
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_mode_reread_blocks_order_send_when_halted(db_session):
    """Rule 6: HALTED mode blocks order_send on AUTO, COPILOT, and MANUAL paths."""
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig_mode = st.execution_mode
    st.execution_mode = "HALTED"
    db_session.commit()

    fake = _fake_mt5()
    try:
        with patch.dict("sys.modules", {"MetaTrader5": fake}), patch.object(mt5_connector, "is_connected", True):
            r_auto = await order_executor.execute_auto_order(
                symbol="GOLD#", mode="SCALP", magic=1001, direction="BUY", lots=0.05,
                entry=2650.10, sl=2640.10, tp2=2675.10, account_type="DEMO", db=db_session,
            )
            r_cop = await order_executor.execute_copilot_order(
                symbol="GOLD#", mode="SCALP", magic=1001, direction="BUY", lots=0.05,
                planned_entry=2650.10, planned_sl=2640.10, planned_tp2=2675.10, account_type="DEMO", db=db_session,
            )
            r_man = await order_executor.execute_manual_order(
                symbol="GOLD#", order_type="BUY", lots=0.05, sl=2640.10, tp=2675.10, db=db_session,
            )
        assert r_auto.ok is False and r_auto.status == "MODE_HALTED"
        assert r_cop.ok is False and r_cop.status == "MODE_HALTED"
        assert r_man.ok is False and r_man.status == "MODE_HALTED"
        assert fake.order_send.call_count == 0
    finally:
        st.execution_mode = orig_mode
        db_session.commit()


# ---------------------------------------------------------------------------
# 3. Every MetaTrader5 call runs strictly on the single MT5Worker actor thread
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_all_mt5_calls_execute_on_mt5_actor_thread(db_session):
    """Rule 5: Verify account_state, watchdog, scheduler lock, and reconciler all run MT5 calls on MT5Worker."""
    observed_on_actor = []

    fake = _fake_mt5()

    def _record_thread(ret):
        def _fn(*args, **kwargs):
            observed_on_actor.append(mt5_actor.is_on_actor_thread())
            return ret
        return _fn

    fake.account_info.side_effect = _record_thread(
        SimpleNamespace(equity=10000.0, balance=10000.0, margin=0.0, margin_free=10000.0, profit=0.0)
    )
    fake.terminal_info.side_effect = _record_thread(SimpleNamespace(connected=True))
    fake.positions_get.side_effect = _record_thread([])
    fake.orders_get.side_effect = _record_thread([])
    fake.history_deals_get.side_effect = _record_thread([])

    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    wd = WatchdogService()
    rec = DealReconciler()

    with patch.dict("sys.modules", {"MetaTrader5": fake}), patch.object(mt5_connector, "is_connected", True):
        account_state_service.get_account_state(db=db_session)
        assert await wd.check_mt5() is True
        ok_lock, _ = sched._check_symbol_open_position_lock("GOLD#", db_session)
        assert ok_lock is True
        rec.reconcile_open_and_submitting_sync(db=db_session)

    assert len(observed_on_actor) >= 6
    assert all(observed_on_actor), f"Found direct non-actor MT5 calls: {observed_on_actor}"

    # Verify dead duplicate scheduler loops were removed
    assert not hasattr(sched, "_protection_loop")
    assert not hasattr(sched, "_reconcile_loop")


# ---------------------------------------------------------------------------
# 4. RiskGovernor enforces EVERY Section 7 limit
# ---------------------------------------------------------------------------
def _clean_ledger_and_rg(db):
    db.query(TradeLedger).filter(TradeLedger.position_id.between(910000, 919999)).delete(synchronize_session=False)
    db.query(RiskGovernorState).delete(synchronize_session=False)
    db.commit()


def test_risk_governor_all_section7_limits(db_session):
    """Section 7 & 10: Every limit blocks new orders and triggers its exact specified action."""
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig = (
        st.execution_mode,
        st.active_account_type,
        st.daily_dd_limit_pct,
        st.weekly_dd_limit_pct,
        st.monthly_dd_limit_pct,
        st.max_margin_usage_pct,
        st.max_total_open_risk_pct,
        st.kill_switch_max_consecutive_losses,
        st.consecutive_loss_pause_hours,
        st.max_net_currency_exposure,
        st.live_small_risk_pct,
    )
    t_now = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)  # Wednesday

    try:
        st.execution_mode = "AUTO"
        st.active_account_type = "DEMO"
        st.daily_dd_limit_pct = Decimal("2.00")
        st.weekly_dd_limit_pct = Decimal("4.00")
        st.monthly_dd_limit_pct = Decimal("8.00")
        st.max_margin_usage_pct = Decimal("15.00")
        st.max_total_open_risk_pct = Decimal("2.00")
        st.kill_switch_max_consecutive_losses = 4
        st.consecutive_loss_pause_hours = 4
        st.max_net_currency_exposure = 2
        st.live_small_risk_pct = Decimal("0.10")
        db_session.commit()
        _clean_ledger_and_rg(db_session)

        # Seed persisted baselines at $10,000
        risk_governor.sync_baselines(db_session, account_type="DEMO", current_equity=10000.0, now_dt=t_now)

        # (a) Reduce-only multiplier clamp [0.0, 1.0]: never increases > 1.0, 0.0 pauses
        assert clamp_adaptive_risk_multiplier(2.5) == 1.0
        assert clamp_adaptive_risk_multiplier(-0.3) == 0.0
        dec_zero = risk_governor.evaluate_pre_trade(
            db_session, symbol="GOLD#", direction="BUY", proposed_risk_pct=0.50,
            learned_multiplier=0.0, account_type="DEMO", now_dt=t_now,
        )
        assert not dec_zero.allowed and dec_zero.code == "ADAPTIVE_RISK_PAUSED"

        # (b) LIVE_SMALL stage sizes down to 0.10%
        snap_ok = AccountSnapshot("DEMO", 10000.0, 10000.0, 200.0, 9800.0, 0.0, "MT5_LIVE", t_now, 0.0, False)
        dec_small = risk_governor.evaluate_pre_trade(
            db_session, symbol="GOLD#", direction="BUY", proposed_risk_pct=0.50,
            lifecycle_stage="LIVE_SMALL", account_type="DEMO",
            account_snapshot_override=snap_ok, now_dt=t_now,
        )
        assert dec_small.allowed and dec_small.action == "SIZE_DOWN"
        assert dec_small.effective_risk_pct == pytest.approx(0.10)

        # (c) Margin ceiling (15%): $1600 / $10000 = 16% -> REJECT
        snap_margin = AccountSnapshot("DEMO", 10000.0, 10000.0, 1600.0, 8400.0, 0.0, "MT5_LIVE", t_now, 0.0, False)
        dec_m = risk_governor.evaluate_pre_trade(
            db_session, symbol="GOLD#", direction="BUY", proposed_risk_pct=0.50,
            account_type="DEMO", account_snapshot_override=snap_margin, now_dt=t_now,
        )
        assert not dec_m.allowed and dec_m.code == "MARGIN_CEILING_BREACHED"

        # (d) Total open risk (2.0% equity = $200): existing $180 + proposed $50 = $230 (2.3%) -> REJECT
        db_session.add(TradeLedger(
            account_type="DEMO", position_id=910001, order_ticket=910001, symbol="GOLD#", magic_number=1001,
            mode="SCALP", direction="BUY", status="OPEN", lots=Decimal("0.18"), initial_lots=Decimal("0.18"),
            entry_price=Decimal("2650.00"), sl=Decimal("2640.00"), initial_sl=Decimal("2640.00"),
            tp1=Decimal("2670.00"), tp2=Decimal("2680.00"), opened_at_utc=t_now - timedelta(minutes=10),
        ))
        db_session.commit()
        dec_open = risk_governor.evaluate_pre_trade(
            db_session, symbol="EURUSD#", direction="BUY", proposed_risk_pct=0.50, proposed_risk_usd=50.0,
            account_type="DEMO", account_snapshot_override=snap_ok, now_dt=t_now,
        )
        assert not dec_open.allowed and dec_open.code == "TOTAL_OPEN_RISK_PCT_CAP"
        _clean_ledger_and_rg(db_session)
        risk_governor.sync_baselines(db_session, account_type="DEMO", current_equity=10000.0, now_dt=t_now)

        # (e) Net FX currency exposure (+/-2): EURUSD BUY + GBPUSD BUY + AUDUSD BUY => USD = -3 -> REJECT
        for pid, sym in [(910010, "EURUSD#"), (910011, "GBPUSD#")]:
            db_session.add(TradeLedger(
                account_type="DEMO", position_id=pid, order_ticket=pid, symbol=sym, magic_number=1001,
                mode="SCALP", direction="BUY", status="OPEN", lots=Decimal("0.01"), initial_lots=Decimal("0.01"),
                entry_price=Decimal("1.1000"), sl=Decimal("1.0950"), initial_sl=Decimal("1.0950"),
                tp1=Decimal("1.1100"), tp2=Decimal("1.1150"), opened_at_utc=t_now - timedelta(minutes=10),
            ))
        db_session.commit()
        dec_ccy = risk_governor.evaluate_pre_trade(
            db_session, symbol="AUDUSD#", direction="BUY", proposed_risk_pct=0.25, proposed_risk_usd=10.0,
            account_type="DEMO", account_snapshot_override=snap_ok, now_dt=t_now,
        )
        assert not dec_ccy.allowed and dec_ccy.code == "NET_CURRENCY_EXPOSURE_CAP"
        _clean_ledger_and_rg(db_session)
        risk_governor.sync_baselines(db_session, account_type="DEMO", current_equity=10000.0, now_dt=t_now)

        # (f) Rolling correlated cluster (> 0.80): GOLD# & SILVER# moving together -> REJECT
        base_series = 100.0 + np.cumsum(np.sin(np.linspace(0, 12, 60)) * 0.5 + 0.1)
        price_dfs = {
            "GOLD#": pd.DataFrame({"close": base_series * 26.0}),
            "SILVER#": pd.DataFrame({"close": base_series * 0.30}),
        }
        db_session.add(TradeLedger(
            account_type="DEMO", position_id=910020, order_ticket=910020, symbol="GOLD#", magic_number=1001,
            mode="SCALP", direction="BUY", status="OPEN", lots=Decimal("0.01"), initial_lots=Decimal("0.01"),
            entry_price=Decimal("2650.00"), sl=Decimal("2645.00"), initial_sl=Decimal("2645.00"),
            tp1=Decimal("2660.00"), tp2=Decimal("2670.00"), opened_at_utc=t_now - timedelta(minutes=10),
        ))
        db_session.commit()
        dec_corr = risk_governor.evaluate_pre_trade(
            db_session, symbol="SILVER#", direction="BUY", proposed_risk_pct=0.25, proposed_risk_usd=10.0,
            account_type="DEMO", account_snapshot_override=snap_ok, price_dfs=price_dfs, now_dt=t_now,
        )
        assert not dec_corr.allowed and dec_corr.code == "CORRELATED_CLUSTER_CAP"
        _clean_ledger_and_rg(db_session)
        risk_governor.sync_baselines(db_session, account_type="DEMO", current_equity=10000.0, now_dt=t_now)

        # (g) Per-combination DD >= 2x expected MC DD -> PROBATION
        dec_combo = risk_governor.evaluate_pre_trade(
            db_session, symbol="GOLD#", direction="BUY", proposed_risk_pct=0.25, proposed_risk_usd=10.0,
            account_type="DEMO", account_snapshot_override=snap_ok,
            combination_id=42, combination_dd_r=12.5, combination_expected_mc_dd_r=6.0, now_dt=t_now,
        )
        assert not dec_combo.allowed and dec_combo.action == "PROBATION_COMBO"

        # (h) Consecutive losses (4) -> Pause 4h
        for i in range(4):
            db_session.add(TradeLedger(
                account_type="DEMO", position_id=910030 + i, order_ticket=910030 + i, symbol="EURUSD#",
                magic_number=1001, mode="SCALP", direction="BUY", status="CLOSED",
                lots=Decimal("0.01"), initial_lots=Decimal("0.01"),
                entry_price=Decimal("1.1000"), sl=Decimal("1.0980"), initial_sl=Decimal("1.0980"),
                tp1=Decimal("1.1030"), tp2=Decimal("1.1050"), net_pnl=Decimal("-15.00"), exit_reason="SL_HIT",
                opened_at_utc=t_now - timedelta(minutes=60 - i * 10),
                closed_at_utc=t_now - timedelta(minutes=50 - i * 10),
            ))
        db_session.commit()
        dec_cl = risk_governor.evaluate_pre_trade(
            db_session, symbol="GOLD#", direction="BUY", proposed_risk_pct=0.25, proposed_risk_usd=10.0,
            account_type="DEMO", account_snapshot_override=snap_ok, now_dt=t_now,
        )
        assert not dec_cl.allowed and dec_cl.action == "PAUSE_CONSEC_LOSS"
        _clean_ledger_and_rg(db_session)
        risk_governor.sync_baselines(db_session, account_type="DEMO", current_equity=10000.0, now_dt=t_now)

        # (i) Daily loss >= 2.0% ($220 floating/equity drop) -> HALT_DAILY until next broker day
        snap_daily = AccountSnapshot("DEMO", 9780.0, 10000.0, 100.0, 9680.0, -220.0, "MT5_LIVE", t_now, 0.0, False)
        dec_daily = risk_governor.evaluate_pre_trade(
            db_session, symbol="GOLD#", direction="BUY", proposed_risk_pct=0.25,
            account_type="DEMO", account_snapshot_override=snap_daily, floating_pnl_override=-220.0, now_dt=t_now,
        )
        assert not dec_daily.allowed and dec_daily.action == "HALT_DAILY"
        _clean_ledger_and_rg(db_session)
        risk_governor.sync_baselines(db_session, account_type="DEMO", current_equity=10000.0, now_dt=t_now)

        # (j) Weekly loss >= 4.0% ($450 drop) -> HALT_WEEKLY + operator ack required
        snap_weekly = AccountSnapshot("DEMO", 9550.0, 9550.0, 0.0, 9550.0, 0.0, "MT5_LIVE", t_now, 0.0, False)
        dec_weekly = risk_governor.evaluate_pre_trade(
            db_session, symbol="GOLD#", direction="BUY", proposed_risk_pct=0.25,
            account_type="DEMO", account_snapshot_override=snap_weekly, now_dt=t_now,
        )
        assert not dec_weekly.allowed and dec_weekly.action == "HALT_WEEKLY"
        rg_state = db_session.query(RiskGovernorState).filter_by(account_type="DEMO").first()
        assert rg_state.weekly_lock_ack_required is True
        risk_governor.acknowledge_weekly_lock(db_session, account_type="DEMO")
        db_session.refresh(rg_state)
        assert rg_state.weekly_lock_ack_required is False
        _clean_ledger_and_rg(db_session)
        risk_governor.sync_baselines(db_session, account_type="DEMO", current_equity=10000.0, now_dt=t_now)

        # (k) Monthly / peak-to-trough DD >= 8.0% ($850 drop) -> HALTED + operator review
        snap_monthly = AccountSnapshot("DEMO", 9150.0, 9150.0, 0.0, 9150.0, 0.0, "MT5_LIVE", t_now, 0.0, False)
        dec_monthly = risk_governor.evaluate_pre_trade(
            db_session, symbol="GOLD#", direction="BUY", proposed_risk_pct=0.25,
            account_type="DEMO", account_snapshot_override=snap_monthly, now_dt=t_now,
        )
        assert not dec_monthly.allowed and dec_monthly.action == "HALTED_MONTHLY"
        db_session.refresh(st)
        assert st.execution_mode == "HALTED"
    finally:
        _clean_ledger_and_rg(db_session)
        (
            st.execution_mode,
            st.active_account_type,
            st.daily_dd_limit_pct,
            st.weekly_dd_limit_pct,
            st.monthly_dd_limit_pct,
            st.max_margin_usage_pct,
            st.max_total_open_risk_pct,
            st.kill_switch_max_consecutive_losses,
            st.consecutive_loss_pause_hours,
            st.max_net_currency_exposure,
            st.live_small_risk_pct,
        ) = orig
        db_session.commit()


# ---------------------------------------------------------------------------
# 5. Python -> EA 5s heartbeat file + EA backstop (+1%)
# ---------------------------------------------------------------------------
def test_watchdog_writes_python_to_ea_heartbeat(tmp_path):
    wd = WatchdogService()
    hb = wd.write_python_heartbeat(
        heartbeat_dir=tmp_path,
        execution_mode="AUTO",
        daily_dd_limit_pct=2.0,
        heartbeat_timeout_sec=120,
    )
    assert hb is not None and hb.exists()
    data = json.loads(hb.read_text(encoding="utf-8"))
    assert data["execution_mode"] == "AUTO"
    assert data["daily_dd_limit_pct"] == 2.0
    assert data["ea_backstop_dd_pct"] == 3.0
    assert data["heartbeat_timeout_sec"] == 120
    assert int(data["epoch_utc"]) > 1_700_000_000


# ---------------------------------------------------------------------------
# 6. Production code NEVER imports backend.tests or synthetic generators
# ---------------------------------------------------------------------------
def test_production_never_imports_test_or_synthetic_generators():
    app_root = Path(__file__).resolve().parents[1] / "app"
    violations = []
    for py_file in app_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8-sig"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("backend.tests") or "synthetic_generator" in alias.name:
                        violations.append(f"{py_file}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith("backend.tests") or "synthetic_generator" in mod:
                    violations.append(f"{py_file}: from {mod} import ...")
    assert violations == [], f"Production code imports forbidden test/synthetic modules: {violations}"


# ---------------------------------------------------------------------------
# 7. Security hygiene: .env.example & .gitignore
# ---------------------------------------------------------------------------
def test_env_example_and_gitignore_hygiene():
    repo_root = Path(__file__).resolve().parents[2]
    env_ex = (repo_root / ".env.example").read_text(encoding="utf-8")
    for key in ("API_AUTH_TOKEN=", "CORS_ORIGINS=", "MT5_FILES_DIR="):
        assert key in env_ex, f"Missing {key} in .env.example"

    gi = (repo_root / ".gitignore").read_text(encoding="utf-8")
    for entry in (".env", "setup_mysql.sql"):
        assert entry in gi, f"Missing {entry} in .gitignore"


# ---------------------------------------------------------------------------
# 8. Real Daily-Loss Trip (RiskGovernor 2%) STILL blocks after HALTED -> AUTO switch
# ---------------------------------------------------------------------------
def test_real_daily_loss_trip_still_blocks_after_manual_halt_to_auto_switch(db_session):
    """Item 1: A real 2% daily-loss trip keeps blocking new orders until next broker day even if
    execution_mode is manually switched from HALTED back to AUTO."""
    st = db_session.query(AppSettings).filter_by(id=1).first()
    orig_mode = st.execution_mode
    orig_dd = st.daily_dd_limit_pct
    t_day1 = datetime(2026, 7, 8, 14, 0, tzinfo=timezone.utc)
    t_same_day_later = datetime(2026, 7, 8, 16, 0, tzinfo=timezone.utc)
    t_next_broker_day = datetime(2026, 7, 9, 0, 10, tzinfo=timezone.utc)  # past 22:00 UTC rollover

    try:
        st.execution_mode = "AUTO"
        st.active_account_type = "DEMO"
        st.daily_dd_limit_pct = Decimal("2.00")
        db_session.commit()
        _clean_ledger_and_rg(db_session)

        # Snapshot $10,000 daily baseline
        risk_governor.sync_baselines(db_session, account_type="DEMO", current_equity=10000.0, now_dt=t_day1)

        # Trigger real 2.5% daily loss ($250 drop) via kill switch -> sets HALTED + daily_halt_until_utc
        ks = risk_governor.evaluate_kill_switches(
            db_session, mt5_connected=True, now_dt=t_day1, daily_dd_pct_override=2.5
        )
        assert ks["tripped"] is True
        assert ks["type"] == "DAILY_DD_KILL_SWITCH"
        db_session.refresh(st)
        assert st.execution_mode == "HALTED"

        # Operator manually flips execution_mode back to AUTO on the SAME broker day
        st.execution_mode = "AUTO"
        db_session.commit()

        # RiskGovernor MUST STILL block new orders until next broker day!
        snap_same = AccountSnapshot("DEMO", 9900.0, 9900.0, 0.0, 9900.0, 0.0, "MT5_LIVE", t_same_day_later, 0.0, False)
        dec_blocked = risk_governor.evaluate_pre_trade(
            db_session,
            symbol="GOLD#",
            direction="BUY",
            proposed_risk_pct=0.25,
            account_type="DEMO",
            account_snapshot_override=snap_same,
            now_dt=t_same_day_later,
        )
        assert dec_blocked.allowed is False
        assert dec_blocked.action == "HALT_DAILY"
        assert dec_blocked.code == "DAILY_DD_HALTED"

        # Scheduler circuit breaker MUST ALSO block even after in-memory flag reset
        sched = LiveIntervalScheduler(session_factory=lambda: db_session)
        with patch("backend.app.ai_brain.scheduler.now_utc", return_value=t_same_day_later), \
             patch("backend.app.ai_brain.scheduler.account_state_service.get_account_state", return_value=snap_same):
            ok_cb, msg_cb = sched._check_daily_drawdown_circuit_breaker(db_session)
        assert ok_cb is False
        assert "CIRCUIT_BREAKER" in msg_cb

        # Next broker day (past broker 00:00 rollover) -> daily halt clears automatically
        snap_next = AccountSnapshot("DEMO", 9900.0, 9900.0, 0.0, 9900.0, 0.0, "MT5_LIVE", t_next_broker_day, 0.0, False)
        dec_next = risk_governor.evaluate_pre_trade(
            db_session,
            symbol="GOLD#",
            direction="BUY",
            proposed_risk_pct=0.25,
            account_type="DEMO",
            account_snapshot_override=snap_next,
            now_dt=t_next_broker_day,
        )
        assert dec_next.allowed is True
    finally:
        _clean_ledger_and_rg(db_session)
        st.execution_mode = orig_mode
        st.daily_dd_limit_pct = orig_dd
        db_session.commit()
