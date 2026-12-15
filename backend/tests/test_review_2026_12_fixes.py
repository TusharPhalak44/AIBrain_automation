"""Regression tests for the December 2026 code review fixes (see REVIEW_REPORT_2026-12.md).

Every test uses mocked MetaTrader5 objects; nothing here talks to a broker.
"""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.ai_brain.gate_chain import GateCapabilities
from backend.app.ai_brain.scheduler import LiveIntervalScheduler
from backend.app.core.clock_sync import now_utc
from backend.app.db.models import AppSettings, TradeLedger
from backend.app.mt5_bridge.connector import mt5_connector


def _fake_mt5_base():
    fake = MagicMock()
    fake.ORDER_TYPE_BUY = 0
    fake.ORDER_TYPE_SELL = 1
    fake.ORDER_FILLING_FOK = 0
    fake.ORDER_FILLING_IOC = 1
    fake.ORDER_FILLING_RETURN = 2
    fake.TRADE_ACTION_DEAL = 1
    fake.TRADE_ACTION_SLTP = 6
    fake.TRADE_RETCODE_DONE = 10009
    fake.DEAL_ENTRY_IN = 0
    fake.DEAL_ENTRY_OUT = 1
    fake.DEAL_ENTRY_INOUT = 2
    return fake


# --------------------------------------------------------------------------------------
# 1. Live scan re-runs every operational guard at dispatch time
# --------------------------------------------------------------------------------------
def test_live_scan_capabilities_enforce_breaker_cooldown_session_and_news():
    caps = GateCapabilities.for_live_scan()
    assert caps.check_circuit_breaker is True
    assert caps.check_cooldown is True
    assert caps.check_session_matrix is True
    assert caps.check_news_blackout is True
    assert caps.check_weekend is True
    assert GateCapabilities.for_plan_dispatch().check_news_blackout is True


# --------------------------------------------------------------------------------------
# 2. "Tighten SL" can never loosen the stop
# --------------------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "direction,cur_sl,price,new_sl,should_send",
    [
        ("BUY", 2650.0, 2660.0, 2645.0, False),   # lower than current SL -> would loosen
        ("BUY", 2650.0, 2660.0, 2661.0, False),   # above price -> invalid
        ("BUY", 2650.0, 2660.0, 2655.0, True),    # genuine tighten
        ("SELL", 2670.0, 2660.0, 2675.0, False),  # higher than current SL -> would loosen
        ("SELL", 2670.0, 2660.0, 2665.0, True),   # genuine tighten
    ],
)
async def test_live_protection_only_tightens(direction, cur_sl, price, new_sl, should_send):
    from backend.app.ai_brain.position_manager import PositionManager

    fake = _fake_mt5_base()
    fake.terminal_info.return_value = SimpleNamespace(connected=True)
    fake.positions_get.return_value = [SimpleNamespace(sl=cur_sl, price_current=price)]
    sent = []
    fake.order_send.side_effect = lambda req: sent.append(dict(req)) or SimpleNamespace(retcode=10009)

    async def _run_pos(fn, *a, **k):
        return fn(*a, **k)

    with patch.dict("sys.modules", {"MetaTrader5": fake}), patch(
        "backend.app.ai_brain.position_manager.mt5_actor.run_position", side_effect=_run_pos
    ):
        await PositionManager._execute_live_protection_action(
            ticket=111,
            symbol="GOLD#",
            direction=direction,
            volume=0.1,
            magic=1001,
            digits=2,
            close_now=False,
            new_sl=new_sl,
            cur_tp=0.0,
            comment="REVERSAL_PROTECT_EXIT",
        )
    assert (len(sent) == 1) is should_send


# --------------------------------------------------------------------------------------
# 3. Reconciler never force-closes PAPER rows or the other account's rows
# --------------------------------------------------------------------------------------
def test_reconciler_ignores_paper_and_other_account_rows(db_session):
    from backend.app.mt5_bridge.deal_reconciler import reconcile_open_trades_with_mt5

    st = db_session.query(AppSettings).filter_by(id=1).first()
    prev_acc = st.active_account_type
    st.active_account_type = "DEMO"
    db_session.commit()

    tickets = (770001, 770002)
    db_session.query(TradeLedger).filter(TradeLedger.position_id.in_(tickets)).delete(synchronize_session=False)
    db_session.commit()
    for tkt, acc in zip(tickets, ("PAPER", "LIVE")):
        db_session.add(
            TradeLedger(
                account_type=acc, position_id=tkt, order_ticket=tkt, symbol="GOLD#", magic_number=1001,
                mode="SCALP", direction="BUY", status="OPEN", lots=Decimal("0.05"), initial_lots=Decimal("0.05"),
                entry_price=Decimal("2650.00"), sl=Decimal("2640.00"), initial_sl=Decimal("2640.00"),
                tp1=Decimal("2665.00"), tp2=Decimal("2675.00"), opened_at_utc=now_utc(),
            )
        )
    db_session.commit()

    fake = _fake_mt5_base()
    fake.terminal_info.return_value = SimpleNamespace(connected=True)
    fake.positions_get.return_value = []
    fake.history_deals_get.return_value = None
    try:
        with patch.dict("sys.modules", {"MetaTrader5": fake}):
            reconcile_open_trades_with_mt5(db_session)
        db_session.expire_all()
        rows = db_session.query(TradeLedger).filter(TradeLedger.position_id.in_(tickets)).all()
        assert {r.status for r in rows} == {"OPEN"}
    finally:
        db_session.query(TradeLedger).filter(TradeLedger.position_id.in_(tickets)).delete(synchronize_session=False)
        st.active_account_type = prev_acc
        db_session.commit()


# --------------------------------------------------------------------------------------
# 4. DealReconciler includes the entry-deal commission in net P&L
# --------------------------------------------------------------------------------------
def test_deal_reconciler_counts_entry_commission():
    from backend.app.mt5_bridge.deal_reconciler import DealReconciler

    dr = DealReconciler()
    exit_deals = [{"profit": 20.0, "commission": -3.5, "swap": 0.0, "price": 2660.0, "symbol": "GOLD#",
                   "magic": 1001, "reason": 5, "comment": "tp", "time": int(now_utc().timestamp())}]
    entry_deals = [{"profit": 0.0, "commission": -3.5, "swap": 0.0}]
    with patch("backend.app.mt5_bridge.deal_reconciler.watchdog") as wd:
        wd.db_healthy = False  # spool path: no DB write, returns summary
        summary = dr.process_position_deals(990001, exit_deals, entry_deals=entry_deals)
    assert summary["commission"] == pytest.approx(-7.0)
    assert summary["net_pnl"] == pytest.approx(13.0)


# --------------------------------------------------------------------------------------
# 5. Executor honours the gate-approved (adaptively reduced) risk and accepts partial fills
# --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_executor_uses_risk_override_and_accepts_partial_fill(db_session):
    from backend.app.mt5_bridge.order_executor import order_executor

    fake = _fake_mt5_base()
    fake.symbol_info.return_value = SimpleNamespace(
        digits=2, filling_mode=2, trade_contract_size=100.0, trade_tick_size=0.01, trade_tick_value=1.0,
        volume_min=0.01, volume_max=100.0, volume_step=0.01,
    )
    fake.symbol_info_tick.return_value = SimpleNamespace(ask=2650.10, bid=2650.00, time=1_800_000_000)
    fake.account_info.return_value = SimpleNamespace(equity=10000.0)
    sent = []

    def _send(req):
        sent.append(dict(req))
        return SimpleNamespace(retcode=10010, order=990011, price=req["price"], volume=req["volume"], comment="PARTIAL")

    fake.order_send.side_effect = _send

    async def _run_pos(fn, *a, **k):
        return fn(*a, **k)

    st = db_session.query(AppSettings).filter_by(id=1).first()
    prev_cap = st.max_dollar_risk_per_trade
    st.max_dollar_risk_per_trade = Decimal("100000")
    db_session.commit()
    try:
        with patch.dict("sys.modules", {"MetaTrader5": fake}), patch.object(mt5_connector, "is_connected", True):
            full = await order_executor.execute_auto_order(
                symbol="GOLD#", mode="SCALP", magic=1001, direction="BUY", lots=0.0, entry=2650.10,
                sl=2640.10, tp2=2680.0, account_type="DEMO", db=db_session, atr14=4.0, actor_runner=_run_pos,
            )
            reduced = await order_executor.execute_auto_order(
                symbol="GOLD#", mode="SCALP", magic=1001, direction="BUY", lots=0.0, entry=2650.10,
                sl=2640.10, tp2=2680.0, account_type="DEMO", db=db_session, atr14=4.0, actor_runner=_run_pos,
                risk_pct_override=0.10,
            )
        assert full.ok is True and full.status == "EXECUTED"  # 10010 partial fill is a real position
        assert sent[1]["volume"] < sent[0]["volume"]
    finally:
        st.max_dollar_risk_per_trade = prev_cap
        db_session.commit()


# --------------------------------------------------------------------------------------
# 6. Daily breaker counts a multi-day swing closed today, independent of P&L epoch resets
# --------------------------------------------------------------------------------------
def test_circuit_breaker_counts_multiday_swing_loss(db_session):
    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    now = now_utc()
    db_session.query(TradeLedger).filter(TradeLedger.position_id == 770101).delete(synchronize_session=False)
    db_session.commit()
    db_session.add(
        TradeLedger(
            account_type="DEMO", position_id=770101, order_ticket=770101, symbol="GOLD#", magic_number=2001,
            mode="SWING", direction="BUY", status="CLOSED", lots=Decimal("0.50"), initial_lots=Decimal("0.50"),
            entry_price=Decimal("2650.00"), sl=Decimal("2600.00"), initial_sl=Decimal("2600.00"),
            tp1=Decimal("2700.00"), tp2=Decimal("2750.00"), exit_price=Decimal("2600.00"),
            gross_pnl=Decimal("-500.00"), commission=Decimal("0"), swap=Decimal("0"), net_pnl=Decimal("-500.00"),
            exit_reason="SL_HIT", opened_at_utc=now - timedelta(days=3), closed_at_utc=now - timedelta(minutes=1),
        )
    )
    db_session.commit()
    snap = SimpleNamespace(equity=5000.0, floating_pnl=0.0)
    try:
        with patch("backend.app.ai_brain.scheduler.account_state_service.get_account_state", return_value=snap), \
                patch.object(mt5_connector, "is_connected", False), \
                patch("backend.app.db.epoch_utils.get_pnl_reset_timestamp", return_value=now):
            ok, msg = sched._check_daily_drawdown_circuit_breaker(db_session)
        assert ok is False and "CIRCUIT_BREAKER" in msg
    finally:
        db_session.query(TradeLedger).filter(TradeLedger.position_id == 770101).delete(synchronize_session=False)
        db_session.commit()


# --------------------------------------------------------------------------------------
# 7. Telegram /start never auto-promotes a stranger to admin
# --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_telegram_start_does_not_autolink_admin(db_session):
    from backend.app.telegram_reports.telegram_bot import telegram_service

    st = db_session.query(AppSettings).filter_by(id=1).first()
    prev_admin, prev_user = st.telegram_admin_chat_id, st.telegram_bot_username
    st.telegram_admin_chat_id = "@SomeTestBot"  # invalid admin id (bot username) -> used to trigger auto-link
    st.telegram_bot_username = "SomeTestBot"
    db_session.commit()
    try:
        with patch.object(telegram_service, "send_message", new=AsyncMock(return_value=True)):
            await telegram_service.handle_update(
                {"message": {"chat": {"id": 424242}, "from": {"is_bot": False}, "text": "/start"}}
            )
        db_session.expire_all()
        st2 = db_session.query(AppSettings).filter_by(id=1).first()
        assert st2.telegram_admin_chat_id != "424242"
    finally:
        st.telegram_admin_chat_id, st.telegram_bot_username = prev_admin, prev_user
        db_session.commit()


# --------------------------------------------------------------------------------------
# 8. Copilot approval is refused while HALTED
# --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_copilot_approval_refused_when_halted(db_session):
    st = db_session.query(AppSettings).filter_by(id=1).first()
    prev_mode = st.execution_mode
    st.execution_mode = "HALTED"
    db_session.query(TradeLedger).filter(TradeLedger.idempotency_key == "review-test-copilot").delete(synchronize_session=False)
    db_session.commit()
    trade = TradeLedger(
        account_type="DEMO", position_id=0, order_ticket=0, symbol="GOLD#", magic_number=1001, mode="SCALP",
        direction="BUY", status="PLANNED", lots=Decimal("0.05"), initial_lots=Decimal("0.05"),
        entry_price=Decimal("2650.00"), sl=Decimal("2640.00"), initial_sl=Decimal("2640.00"),
        tp1=Decimal("2665.00"), tp2=Decimal("2675.00"), opened_at_utc=now_utc(),
        staged_expires_at_utc=now_utc() + timedelta(minutes=30), idempotency_key="review-test-copilot",
    )
    db_session.add(trade)
    db_session.commit()
    sched = LiveIntervalScheduler(session_factory=lambda: db_session)
    try:
        with patch("backend.app.ai_brain.scheduler.order_executor.execute_copilot_order", new=AsyncMock()) as ex:
            ok, msg = await sched.approve_copilot_setup(trade.id, db=db_session)
        assert ok is False and "HALTED" in msg
        ex.assert_not_called()
    finally:
        db_session.query(TradeLedger).filter(TradeLedger.idempotency_key == "review-test-copilot").delete(synchronize_session=False)
        st.execution_mode = prev_mode
        db_session.commit()
